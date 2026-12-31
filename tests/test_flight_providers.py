"""Unit tests for actions/flight_providers.py and services/flight_poller.py."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from actions import flight_finder as ff
from actions import flight_providers as fp
from services import flight_poller as poller


def _sample_serpapi_flight(
    price: int = 1280,
    airline: str = "Qatar Airways",
    dep_time: str = "2027-09-01 18:10",
    arr_time: str = "2027-09-03 06:25",
    total_duration: int = 1455,
    departure_token: str | None = "dep_tok_abc123",
    extensions: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "price": price,
        "total_duration": total_duration,
        "departure_token": departure_token,
        "flights": [
            {
                "airline": airline,
                "departure_airport": {"id": "YYC", "time": dep_time},
                "arrival_airport": {"id": "DOH", "time": "2027-09-02 19:00"},
                "duration": 830,
            },
            {
                "airline": airline,
                "departure_airport": {"id": "DOH", "time": "2027-09-02 22:00"},
                "arrival_airport": {"id": "KTM", "time": arr_time},
                "duration": 285,
            },
        ],
        "layovers": [
            {"duration": 180, "name": "Hamad International Airport", "id": "DOH", "overnight": True}
        ],
        "extensions": extensions if extensions is not None else ["1 carry-on bag included", "1 free checked bag"],
    }


def _make_ledger(tmp_path: Path, monthly_limit: int = 250, poll_budget_limit: int = 150) -> fp.FlightQuotaLedger:
    return fp.FlightQuotaLedger(
        quota_path=tmp_path / "flight_api_quota.json",
        lock_path=tmp_path / ".flight_api_quota.lock",
        monthly_limit=monthly_limit,
        poll_budget_limit=poll_budget_limit,
    )


def test_serpapi_search_exact_one_way_and_round_trip_normalization(tmp_path: Path) -> None:
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.params.get("type") == "2":
            payload = {
                "best_flights": [
                    _sample_serpapi_flight(
                        price=940,
                        airline="Qatar Airways",
                        departure_token=None,
                    )
                ],
                "other_flights": [],
                "search_metadata": {
                    "google_flights_url": "https://www.google.com/travel/flights?tfs=valid_one_way"
                },
            }
        else:
            payload = {
                "best_flights": [
                    _sample_serpapi_flight(
                        price=1650,
                        airline="Air Canada",
                        departure_token="tok_rt_1",
                        extensions=["Separate tickets booked together", "No carry-on bag"],
                    )
                ],
                "other_flights": [],
                "search_metadata": {
                    "google_flights_url": "https://evil.example.com/travel/flights?q=bad"
                },
            }
        return httpx.Response(200, json=payload)

    ledger = _make_ledger(tmp_path)
    transport = httpx.MockTransport(handler)

    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger, transport=transport) as prov:
        out_ow, ret_ow, url_ow, note_ow = prov.search_exact(
            origin="yyc",
            destination="ktm",
            date="2027-09-01",
            passengers=1,
            cabin="business",
            trip_type="one_way",
            currency="CAD",
        )
        assert len(out_ow) == 1
        assert ret_ow == []
        assert note_ow is None
        assert url_ow == "https://www.google.com/travel/flights?tfs=valid_one_way"
        card = out_ow[0]
        assert card["airline"] == "Qatar Airways"
        assert card["price"] == "$940"
        assert card["currency"] == "CAD"
        assert card["stops"] == 1
        assert card["duration"] == "24 hr 15 min"
        assert card["is_round_trip"] is False
        assert card["carry_on"] == 1
        assert card["checked_bags"] == 1
        assert "Hamad International Airport (overnight)" in card["layover"]
        assert card["arrival_date"] == "2027-09-03"

        p0 = seen_requests[0].url.params
        assert p0["engine"] == "google_flights"
        assert p0["departure_id"] == "YYC"
        assert p0["arrival_id"] == "KTM"
        assert p0["type"] == "2"
        assert p0["travel_class"] == "3"
        assert "return_date" not in p0

        out_rt, ret_rt, url_rt, note_rt = prov.search_exact(
            origin="YYC",
            destination="KTM",
            date="2027-09-01",
            return_date="2027-09-15",
            passengers=1,
            cabin="economy",
            trip_type="round_trip",
            currency="CAD",
            fetch_return_legs=False,
        )
        assert len(out_rt) == 1
        assert ret_rt == []
        assert note_rt is None
        assert out_rt[0]["is_round_trip"] is True
        assert out_rt[0]["separate_tickets"] is True
        assert out_rt[0]["carry_on"] == 0
        # Unsafe google_flights_url falls back to canonical Google Flights builder
        assert url_rt.startswith("https://www.google.ca/travel/flights")
        assert "returning+2027-09-15" in url_rt

        p1 = seen_requests[1].url.params
        assert p1["type"] == "1"
        assert p1["return_date"] == "2027-09-15"
        assert p1["travel_class"] == "1"

    assert fp.SerpApiFlightProvider.is_safe_google_flights_url("https://www.google.ca/travel/flights?q=ok")
    assert not fp.SerpApiFlightProvider.is_safe_google_flights_url("http://www.google.com/travel/flights?q=no")
    assert not fp.SerpApiFlightProvider.is_safe_google_flights_url("https://google.com.evil.example/travel/flights")
    assert not fp.SerpApiFlightProvider.is_safe_google_flights_url("https://www.google.com/search?q=flights")


def test_serpapi_auth_header_fallback_and_secret_redaction(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        calls.append({
            "auth": request.headers.get("Authorization"),
            "api_key": request.url.params.get("api_key"),
        })
        if request.headers.get("Authorization") == "Bearer test-serpapi-key-xyz":
            return httpx.Response(401, json={"error": "Bearer unsupported"})
        if request.url.params.get("api_key") == "test-serpapi-key-xyz":
            return httpx.Response(200, json={"best_flights": [_sample_serpapi_flight(departure_token=None)]})
        return httpx.Response(401, json={"error": "Unauthorized"})

    ledger = _make_ledger(tmp_path)
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger, transport=httpx.MockTransport(fallback_handler)) as prov:
        assert prov._auth_mode == "bearer"
        out1, _, _, _ = prov.search_exact("YYC", "KTM", "2027-09-01", trip_type="one_way")
        assert len(out1) == 1
        assert prov._auth_mode == "param"
        assert len(calls) == 2
        assert calls[0]["auth"] == "Bearer test-serpapi-key-xyz" and calls[0]["api_key"] is None
        assert calls[1]["auth"] is None and calls[1]["api_key"] == "test-serpapi-key-xyz"

        # Second call uses cached param mode directly (single HTTP request)
        out2, _, _, _ = prov.search_exact("YYC", "KTM", "2027-09-02", trip_type="one_way")
        assert len(out2) == 1
        assert len(calls) == 3
        assert calls[2]["auth"] is None and calls[2]["api_key"] == "test-serpapi-key-xyz"
        assert ledger.get_status()["used"] == 2

    # Double 401 -> FlightAuthError and 0 quota spent
    ledger_401 = _make_ledger(tmp_path / "d401")
    with fp.SerpApiFlightProvider(
        "test-serpapi-key-xyz",
        ledger=ledger_401,
        transport=httpx.MockTransport(lambda req: httpx.Response(401, json={"error": "Invalid key"})),
    ) as prov_401:
        with pytest.raises(fp.FlightAuthError) as exc_info:
            prov_401.search_exact("YYC", "KTM", "2027-09-01", trip_type="one_way")
        assert "test-serpapi-key-xyz" not in str(exc_info.value)
        assert ledger_401.get_status()["used"] == 0

    # Secret redaction on httpx errors
    raw_err = "GET https://serpapi.com/search.json?engine=google_flights&api_key=test-serpapi-key-xyz failed with Bearer test-serpapi-key-xyz"
    redacted = fp._redact_secrets(raw_err)
    assert "test-serpapi-key-xyz" not in redacted
    assert "api_key=[REDACTED]" in redacted
    assert "Bearer [REDACTED]" in redacted

    ledger_net = _make_ledger(tmp_path / "net")

    def boom_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "failed for https://serpapi.com/search.json?api_key=test-serpapi-key-xyz header Bearer test-serpapi-key-xyz",
            request=request,
        )

    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger_net, transport=httpx.MockTransport(boom_handler)) as prov_net:
        with pytest.raises(fp.FlightProviderError) as net_exc:
            prov_net.search_exact("YYC", "KTM", "2027-09-01", trip_type="one_way")
        assert "test-serpapi-key-xyz" not in str(net_exc.value)
        assert "[REDACTED]" in str(net_exc.value)
        assert ledger_net.get_status()["used"] == 0

    # httpx INFO log redaction filter
    flt = fp._HttpxSecretRedactingFilter()
    rec = logging.LogRecord(
        name="httpx",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='HTTP Request: %s %s "%s"',
        args=("GET", httpx.URL("https://serpapi.com/search.json?engine=google_flights&api_key=test-serpapi-key-xyz"), "HTTP/1.1 200 OK"),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    rendered = rec.getMessage()
    assert "test-serpapi-key-xyz" not in rendered
    assert "api_key=[REDACTED]" in rendered


def test_serpapi_departure_token_credit_control(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("departure_token"):
            return httpx.Response(
                200,
                json={"best_flights": [_sample_serpapi_flight(price=1400, airline="Qatar Airways", departure_token=None)]},
            )
        return httpx.Response(
            200,
            json={"best_flights": [_sample_serpapi_flight(price=1400, airline="Qatar Airways", departure_token="tok_xyz")]},
        )

    # 1) round_trip + fetch_return_legs=True + quota allows -> 2 credits
    ledger1 = _make_ledger(tmp_path / "l1", monthly_limit=10)
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger1, transport=httpx.MockTransport(handler)) as p1:
        out1, ret1, _, _ = p1.search_exact(
            "YYC", "KTM", "2027-09-01", return_date="2027-09-15", trip_type="round_trip", fetch_return_legs=True
        )
        assert len(out1) == 1 and len(ret1) == 1
        assert ledger1.get_status()["used"] == 2

    # 2) round_trip + fetch_return_legs=False -> 1 credit
    ledger2 = _make_ledger(tmp_path / "l2", monthly_limit=10)
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger2, transport=httpx.MockTransport(handler)) as p2:
        out2, ret2, _, _ = p2.search_exact(
            "YYC", "KTM", "2027-09-01", return_date="2027-09-15", trip_type="round_trip", fetch_return_legs=False
        )
        assert len(out2) == 1 and ret2 == []
        assert ledger2.get_status()["used"] == 1

    # 3) one_way + fetch_return_legs=True -> 1 credit
    ledger3 = _make_ledger(tmp_path / "l3", monthly_limit=10)
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger3, transport=httpx.MockTransport(handler)) as p3:
        out3, ret3, _, _ = p3.search_exact("YYC", "KTM", "2027-09-01", trip_type="one_way", fetch_return_legs=True)
        assert len(out3) == 1 and ret3 == []
        assert ledger3.get_status()["used"] == 1

    # 4) round_trip + fetch_return_legs=True + only 1 credit remaining -> 1 credit, graceful no return legs
    ledger4 = _make_ledger(tmp_path / "l4", monthly_limit=1)
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger4, transport=httpx.MockTransport(handler)) as p4:
        out4, ret4, _, _ = p4.search_exact(
            "YYC", "KTM", "2027-09-01", return_date="2027-09-15", trip_type="round_trip", fetch_return_legs=True
        )
        assert len(out4) == 1 and ret4 == []
        assert ledger4.get_status()["used"] == 1


def test_serpapi_carry_on_clamping_and_checked_bags_note(tmp_path: Path) -> None:
    seen_bags: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bags.append(request.url.params.get("bags"))
        return httpx.Response(200, json={"best_flights": [_sample_serpapi_flight(departure_token=None)]})

    ledger = _make_ledger(tmp_path)
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger, transport=httpx.MockTransport(handler)) as prov:
        _, _, _, note1 = prov.search_exact(
            "YYC", "KTM", "2027-09-01", passengers=2, carry_on=3, checked_bags=0, trip_type="one_way"
        )
        assert seen_bags[-1] == "2"
        assert note1 is None

        _, _, _, note2 = prov.search_exact(
            "YYC", "KTM", "2027-09-01", passengers=2, carry_on=1, checked_bags=1, trip_type="one_way"
        )
        assert seen_bags[-1] == "1"
        assert note2 is not None and "checked-bag" in note2.lower()

        _, _, _, note3 = prov.search_exact(
            "YYC", "KTM", "2027-09-01", passengers=1, carry_on=0, checked_bags=2, trip_type="one_way"
        )
        assert seen_bags[-1] is None
        assert note3 is not None and "carry-on" in note3.lower()


def test_serpapi_scan_range_200_day_chunking_and_verify_best(tmp_path: Path) -> None:
    seen_calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen_calls.append(params)
        if params.get("engine") == "google_flights_calendar":
            start = params["date_range_start"]
            if start.startswith("2027-09"):
                return httpx.Response(
                    200,
                    json={
                        "calendar": [
                            {"departure": "2027-09-05", "price": 1320},
                            {"departure": "2027-09-12", "price": 1410},
                            {"departure": "2027-09-20", "price": 1590},
                        ]
                    },
                )
            if start == "2027-01-01":
                return httpx.Response(200, json={"calendar": [{"departure": "2027-03-10", "price": 1450}]})
            return httpx.Response(200, json={"calendar": [{"departure": "2027-08-05", "price": 1290}]})

        return httpx.Response(
            200,
            json={
                "best_flights": [_sample_serpapi_flight(price=1315, airline="Turkish Airlines", departure_token=None)],
                "search_metadata": {"google_flights_url": "https://www.google.com/travel/flights?tfs=verified"},
            },
        )

    # <= 200d, verify_best=False -> 1 credit
    l1 = _make_ledger(tmp_path / "c1")
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=l1, transport=httpx.MockTransport(handler)) as p1:
        res1 = p1.scan_range(
            "YYC", "KTM", "2027-09-01", "2027-09-30", durations=[14], trip_type="round_trip", verify_best=False
        )
        assert res1["status"] == "success"
        assert res1["durations"][0]["price_min"] == 1320
        assert l1.get_status()["used"] == 1

    # <= 200d, verify_best=True -> strictly 1 credit (zero engine="google_flights" calls) + price_ranges
    seen_calls.clear()
    l2 = _make_ledger(tmp_path / "c2")
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=l2, transport=httpx.MockTransport(handler)) as p2:
        res2 = p2.scan_range(
            "YYC", "KTM", "2027-09-01", "2027-09-30", durations=[14], trip_type="round_trip", verify_best=True
        )
        assert res2["status"] == "success"
        assert len(seen_calls) == 1
        assert all(c.get("engine") == "google_flights_calendar" for c in seen_calls)
        assert not any(c.get("engine") == "google_flights" for c in seen_calls)
        vb = res2["durations"][0]["verified_best"]
        assert vb["price_int"] == 1320
        assert vb["date"] == "2027-09-05"
        assert vb["return_date"] == "2027-09-19"
        assert vb["page_url"].startswith("https://www.google.ca/travel/flights")
        assert l2.get_status()["used"] == 1

        ranges = res2["price_ranges"]
        assert len(ranges) == 3
        assert [b["bucket"] for b in ranges] == ["beginning", "mid", "end"]
        assert ranges[0]["min_price"] == 1320 and ranges[0]["best_date"] == "2027-09-05"
        assert ranges[1]["min_price"] == 1410 and ranges[1]["max_price"] == 1590 and ranges[1]["best_date"] == "2027-09-12"
        assert ranges[2]["min_price"] is None and ranges[2]["best_date"] is None
        assert res2["durations"][0]["price_ranges"] == ranges

    # > 200d (227 days: 2027-01-01..2027-08-15) -> 2 calendar chunks merged, verify_best=False -> 2 credits
    seen_calls.clear()
    l3 = _make_ledger(tmp_path / "c3")
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=l3, transport=httpx.MockTransport(handler)) as p3:
        res3 = p3.scan_range(
            "YYC", "KTM", "2027-01-01", "2027-08-15", durations=[14], trip_type="round_trip", verify_best=False
        )
        assert len(seen_calls) == 2
        assert seen_calls[0]["date_range_start"] == "2027-01-01"
        assert seen_calls[0]["date_range_end"] == "2027-07-19"
        assert seen_calls[0]["round_trip_days"] == "14"
        assert seen_calls[1]["date_range_start"] == "2027-07-20"
        assert seen_calls[1]["date_range_end"] == "2027-08-15"
        assert seen_calls[1]["round_trip_days"] == "14"
        merged = res3["durations"][0]["daily_fares"]
        assert merged["2027-03-10"] == 1450
        assert merged["2027-08-05"] == 1290
        assert res3["durations"][0]["price_min"] == 1290
        assert l3.get_status()["used"] == 2


def test_serpapi_http_and_payload_failures(tmp_path: Path) -> None:
    failure_cases: list[tuple[str, Any, type[Exception], bool]] = [
        ("http_401", lambda req: httpx.Response(401, json={"error": "Invalid API key"}), fp.FlightAuthError, False),
        ("http_429", lambda req: httpx.Response(429, text="Too Many Requests"), fp.FlightQuotaExceededError, True),
        ("http_503", lambda req: httpx.Response(503, text="Service Unavailable"), fp.FlightProviderError, False),
        (
            "out_of_searches",
            lambda req: httpx.Response(200, json={"error": "Your account has run out of searches."}),
            fp.FlightQuotaExceededError,
            True,
        ),
        ("non_json_html", lambda req: httpx.Response(200, text="<html><body>Bad Gateway</body></html>"), fp.FlightProviderError, False),
        (
            "read_timeout",
            lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("timed out", request=req)),
            fp.FlightProviderError,
            False,
        ),
    ]

    for label, handler, expected_exc, should_mark_exhausted in failure_cases:
        ledger = _make_ledger(tmp_path / label)
        with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger, transport=httpx.MockTransport(handler)) as prov:
            with pytest.raises(expected_exc):
                prov.search_exact("YYC", "KTM", "2027-09-01", trip_type="one_way")
            status = ledger.get_status()
            assert status["used"] == 0, f"{label} should spend 0 local quota"
            assert status["exhausted"] is should_mark_exhausted

    # Empty flights[] and missing/0 price cards are skipped safely without crashing
    def malformed_cards_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "best_flights": [
                    {"price": 1200, "flights": []},
                    {"price": 0, "flights": [{"airline": "TestAir"}]},
                    {"flights": [{"airline": "TestAir"}]},
                ],
                "other_flights": [],
            },
        )

    ledger_empty = _make_ledger(tmp_path / "empty_cards")
    with fp.SerpApiFlightProvider(
        "test-serpapi-key-xyz", ledger=ledger_empty, transport=httpx.MockTransport(malformed_cards_handler)
    ) as prov_empty:
        out, ret, _, _ = prov_empty.search_exact("YYC", "KTM", "2027-09-01", trip_type="one_way")
        assert out == []
        assert ret == []


def test_quota_ledger_atomic_budget_isolation_rollover_and_corrupt_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = _make_ledger(tmp_path, monthly_limit=250, poll_budget_limit=150)

    ok_poll, _ = ledger.try_consume("google_flights", 150, is_poll=True)
    assert ok_poll is True
    st = ledger.get_status()
    assert st["used"] == 150
    assert st["poll_used"] == 150
    assert st["poll_remaining"] == 0
    assert st["remaining"] == 100

    # 151st poll credit blocked, but 100 interactive credits remain isolated
    can_poll, reason_poll = ledger.can_spend(1, is_poll=True)
    assert can_poll is False and "poll budget" in (reason_poll or "").lower()

    ok_inter, _ = ledger.try_consume("google_flights", 100, is_poll=False)
    assert ok_inter is True
    assert ledger.get_status()["used"] == 250
    assert ledger.get_status()["interactive_used"] == 100
    assert ledger.can_spend(1, is_poll=False)[0] is False

    # Refund restores interactive credits
    after_refund = ledger.refund("google_flights", 10, is_poll=False)
    assert after_refund["used"] == 240
    assert after_refund["interactive_used"] == 90
    assert after_refund["remaining"] == 10

    # Month rollover resets counters and clears exhaustion
    ledger.mark_exhausted("exhausted in old month")
    raw = json.loads(ledger.quota_path.read_text(encoding="utf-8"))
    raw["month"] = "2025-01"
    raw["exhausted_until_month"] = "2025-01"
    ledger.quota_path.write_text(json.dumps(raw), encoding="utf-8")

    rolled = ledger.get_status()
    assert rolled["month"] == datetime.now().strftime("%Y-%m")
    assert rolled["used"] == 0
    assert rolled["poll_used"] == 0
    assert rolled["exhausted"] is False

    # Corrupt JSON recovery enters fail-safe poll_paused=True and quarantines corrupt file
    ledger.quota_path.write_text("{not valid json", encoding="utf-8")
    recovered = ledger.get_status()
    assert recovered["poll_paused"] is True
    assert ledger.can_spend(1, is_poll=True)[0] is False
    assert ledger.can_spend(1, is_poll=False)[0] is True
    quarantined = list(tmp_path.glob("flight_api_quota.json.corrupt.*"))
    assert len(quarantined) == 1


def test_poller_daemon_quota_throttling_debounce_and_month_rollover_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_file = tmp_path / "flight_poll_state.json"
    lock_file = tmp_path / ".flight_poll_state.lock"
    monkeypatch.setattr(poller, "POLL_STATE_FILE", state_file)
    monkeypatch.setattr(poller, "POLL_STATE_LOCK_FILE", lock_file)

    # Atomic save/load roundtrip
    sample_state = poller._default_poll_state(date_str="2027-04-01")
    sample_state["completed_slots"] = ["17:00"]
    poller._save_poll_state(sample_state)
    loaded = poller._load_poll_state()
    assert loaded["date"] == "2027-04-01"
    assert loaded["completed_slots"] == ["17:00"]

    # Throttling 20:30 slot: 2 trackers (120 <= 150) allowed vs 4 trackers (240 > 150) auto-throttled
    monkeypatch.setattr(poller, "can_spend_poll_quota", lambda n: (True, None))
    monkeypatch.setattr(poller, "get_flight_quota_status", lambda: {"poll_remaining": 150})
    apr_1_eve = datetime(2027, 4, 1, 20, 35)

    ok_2, reason_2 = poller._should_run_slot("20:30", 2, loaded, apr_1_eve)
    assert ok_2 is True and reason_2 is None

    ok_4, reason_4 = poller._should_run_slot("20:30", 4, loaded, apr_1_eve)
    assert ok_4 is False and reason_4 is not None and reason_4.startswith("Auto-throttled")

    ok_primary, _ = poller._should_run_slot("17:00", 4, loaded, apr_1_eve)
    assert ok_primary is True

    # Non-spinning debounce when quota_paused=True and last_quota_check is recent
    now_eve = datetime(2027, 4, 1, 17, 5)
    paused_state = poller._default_poll_state(date_str="2027-04-01")
    paused_state["quota_paused"] = True
    paused_state["quota_pause_reason"] = "Monthly SerpApi background poll budget reached"
    paused_state["last_quota_check"] = datetime(2027, 4, 1, 17, 0).isoformat()
    poller._save_poll_state(paused_state)

    class _FakeDateTime(datetime):
        current = now_eve

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(poller, "datetime", _FakeDateTime)
    monkeypatch.setattr(poller, "get_active_trackers", lambda: [{"id": "ft_1"}])

    should_run_calls = 0

    def _spy_should_run(*args, **kwargs):
        nonlocal should_run_calls
        should_run_calls += 1
        return True, None

    monkeypatch.setattr(poller, "_should_run_slot", _spy_should_run)

    daemon = poller.FlightPollerDaemon()

    async def _stop_on_sleep(_secs: float) -> None:
        daemon.stop()

    monkeypatch.setattr(poller.asyncio, "sleep", _stop_on_sleep)
    asyncio.run(daemon.start())
    assert should_run_calls == 0

    # Month rollover (2027-05-01) auto-clears quota_paused and executes poll
    _FakeDateTime.current = datetime(2027, 5, 1, 17, 5)
    poll_executed: list[bool] = []
    monkeypatch.setattr(poller, "poll_all_active_trackers", lambda: poll_executed.append(True) or [])
    asyncio.run(daemon.start())
    assert should_run_calls == 1
    assert poll_executed == [True]
    post_state = poller._load_poll_state()
    assert post_state["date"] == "2027-05-01"
    assert post_state["quota_paused"] is False
    assert "17:00" in post_state["completed_slots"]


def test_provider_and_poller_edge_case_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Same-airport guard (0 credits spent) & round_trip without return_date falls back to one-way (type="2")
    seen_types: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_types.append(request.url.params.get("type", ""))
        return httpx.Response(200, json={"best_flights": [_sample_serpapi_flight(departure_token=None)]})

    ledger = _make_ledger(tmp_path / "edge")
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger, transport=httpx.MockTransport(handler)) as prov:
        with pytest.raises(fp.FlightProviderError, match="same airport"):
            prov.search_exact("KTM", "ktm", "2027-09-01")
        with pytest.raises(fp.FlightProviderError, match="same airport"):
            prov.scan_range("YYC", "yyc", "2027-09-01", "2027-09-30", durations=[14])
        assert ledger.get_status()["used"] == 0

        prov.search_exact("YYC", "KTM", "2027-09-01", return_date=None, trip_type="round_trip")
        assert seen_types == ["2"]

    # 2. Checked bags fee/negative text does not mark checked_bags=1
    assert fp._extract_baggage_from_extensions(["Checked bags for a fee", "Carry-on included"]) == (1, 0)
    assert fp._extract_baggage_from_extensions(["No checked bags included"]) == (None, 0)

    # 3. Calendar duration mismatch filtering
    def cal_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "prices": [
                    {"outbound_date": "2027-09-01", "return_date": "2027-09-15", "price": 1500},
                    {"outbound_date": "2027-09-02", "return_date": "2027-09-09", "price": 900},
                ]
            },
        )

    ledger_cal = _make_ledger(tmp_path / "cal_dur")
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger_cal, transport=httpx.MockTransport(cal_handler)) as p_cal:
        cal_res = p_cal.scan_range("YYC", "KTM", "2027-09-01", "2027-09-30", durations=[14], verify_best=False)
        assert list(cal_res["durations"][0]["daily_fares"].keys()) == ["2027-09-01"]

    # 4. _should_run_slot considers min(poll_remaining, remaining) and 20:30 single remaining slot
    monkeypatch.setattr(poller, "can_spend_poll_quota", lambda n: (True, None))
    monkeypatch.setattr(poller, "get_flight_quota_status", lambda: {"poll_remaining": 100, "remaining": 2})
    ok_low_total, _ = poller._should_run_slot("20:30", 1, poller._default_poll_state(), datetime(2027, 4, 28, 20, 35))
    assert ok_low_total is False

    monkeypatch.setattr(poller, "get_flight_quota_status", lambda: {"poll_remaining": 1, "remaining": 1})
    ok_last_slot, _ = poller._should_run_slot("20:30", 1, poller._default_poll_state(), datetime(2027, 4, 30, 20, 35))
    assert ok_last_slot is True


def test_preferred_window_mid_septemeber_single_query_and_ranges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_ref = datetime(2026, 12, 31)
    resolved = ff._resolve_search_window(
        {"origin": "YYC", "destination": "KTM", "date": "mid Septemeber", "trip_days": 14},
        today=now_ref,
    )
    assert resolved["kind"] == "range"
    assert resolved["preferred_window"] == "mid"
    assert resolved["window_start"] == "2027-09-01"
    assert resolved["window_end"] == "2027-09-30"
    assert resolved["durations"] == [14]

    # Exact date with typo still resolves to exact mode
    exact_typo = ff._resolve_search_window(
        {"origin": "YYC", "destination": "KTM", "date": "Septemeber 15, 2027"},
        today=now_ref,
    )
    assert exact_typo["kind"] == "exact"
    assert exact_typo["date"] == "2027-09-15"

    exact_iso = ff._resolve_search_window(
        {"origin": "YYC", "destination": "KTM", "date": "2027-09-15", "mode": "exact"},
        today=now_ref,
    )
    assert exact_iso["kind"] == "exact"
    assert exact_iso["date"] == "2027-09-15"

    seen_calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen_calls.append(params)
        return httpx.Response(
            200,
            json={
                "calendar": [
                    {"departure": "2027-09-04", "price": 1180},
                    {"departure": "2027-09-14", "price": 1350},
                    {"departure": "2027-09-18", "price": 1420},
                    {"departure": "2027-09-25", "price": 1550},
                ]
            },
        )

    ledger = _make_ledger(tmp_path / "mid_sep")
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger, transport=httpx.MockTransport(handler)) as prov:
        res = prov.scan_range(
            origin="YYC",
            destination="KTM",
            window_start=resolved["window_start"],
            window_end=resolved["window_end"],
            durations=resolved["durations"],
            trip_type=resolved["trip_type"],
            verify_best=True,
            preferred_window=resolved["preferred_window"],
        )

    assert len(seen_calls) == 1
    assert seen_calls[0]["engine"] == "google_flights_calendar"
    assert seen_calls[0]["date_range_start"] == "2027-09-01"
    assert seen_calls[0]["date_range_end"] == "2027-09-30"
    assert ledger.get_status()["used"] == 1

    assert res["preferred_window"] == "mid"
    vb = res["durations"][0]["verified_best"]
    assert vb["date"] == "2027-09-14"
    assert vb["return_date"] == "2027-09-28"
    assert vb["price_int"] == 1350

    buckets = {b["bucket"]: b for b in res["price_ranges"]}
    assert buckets["beginning"]["selected"] is False
    assert buckets["beginning"]["min_price"] == 1180
    assert buckets["mid"]["selected"] is True
    assert buckets["mid"]["min_price"] == 1350
    assert buckets["mid"]["max_price"] == 1420
    assert buckets["mid"]["best_date"] == "2027-09-14"
    assert buckets["end"]["selected"] is False
    assert buckets["end"]["min_price"] == 1550

    spoken = ff._format_range_spoken(res)
    assert "mid-month" in spoken.lower()
    assert "Beginning" in spoken and "Mid" in spoken and "End" in spoken

    # Verify flight_finder_structured passes preferred_window + price_ranges end-to-end
    monkeypatch.setattr(ff, "_resolve_search_window", lambda p, today=None: resolved)
    monkeypatch.setattr(ff, "scan_flexible_range", lambda **kw: {**res, "provider": "serpapi"})
    monkeypatch.setattr(ff, "LAST_SEARCH_CACHE_PATH", tmp_path / "last_flight_search.json")
    structured = ff.flight_finder_structured({"origin": "YYC", "destination": "KTM", "date": "mid Septemeber", "trip_days": 14})
    assert structured["status"] == "ok"
    assert structured["mode"] == "range"
    assert structured["preferred_window"] == "mid"
    assert len(structured["price_ranges"]) == 3
    assert structured["best_option"]["date"] == "2027-09-14"


def test_preferred_window_beginning_and_near_end_buckets(tmp_path: Path) -> None:
    now_sep = datetime(2027, 9, 1)
    r_beg_sep = ff._resolve_search_window(
        {"origin": "YYC", "destination": "KTM", "date": "beginning of September", "trip_type": "one_way"},
        today=datetime(2026, 12, 31),
    )
    assert r_beg_sep["kind"] == "range"
    assert r_beg_sep["preferred_window"] == "beginning"
    assert r_beg_sep["window_start"] == "2027-09-01"
    assert r_beg_sep["window_end"] == "2027-09-30"

    r_beg_month = ff._resolve_search_window(
        {"origin": "YYC", "destination": "KTM", "date": "beginning of the month", "trip_type": "one_way"},
        today=now_sep,
    )
    assert r_beg_month["kind"] == "range"
    assert r_beg_month["preferred_window"] == "beginning"
    assert r_beg_month["window_start"] == "2027-09-01"
    assert r_beg_month["window_end"] == "2027-09-30"

    r_end_sep = ff._resolve_search_window(
        {"origin": "YYC", "destination": "KTM", "date": "near end of September", "trip_days": 14},
        today=datetime(2026, 12, 31),
    )
    assert r_end_sep["kind"] == "range"
    assert r_end_sep["preferred_window"] == "end"
    assert r_end_sep["window_start"] == "2027-09-01"
    assert r_end_sep["window_end"] == "2027-09-30"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "calendar": [
                    {"departure": "2027-09-03", "price": 1240},
                    {"departure": "2027-09-15", "price": 1150},
                    {"departure": "2027-09-24", "price": 1310},
                ]
            },
        )

    ledger1 = _make_ledger(tmp_path / "beg")
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger1, transport=httpx.MockTransport(handler)) as p1:
        res_beg = p1.scan_range(
            "YYC", "KTM", "2027-09-01", "2027-09-30", durations=[None], trip_type="one_way", preferred_window="beginning"
        )
        assert res_beg["durations"][0]["verified_best"]["date"] == "2027-09-03"
        assert res_beg["price_ranges"][0]["selected"] is True
        assert res_beg["price_ranges"][1]["selected"] is False

    ledger2 = _make_ledger(tmp_path / "end")
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger2, transport=httpx.MockTransport(handler)) as p2:
        res_end = p2.scan_range(
            "YYC", "KTM", "2027-09-01", "2027-09-30", durations=[14], trip_type="round_trip", preferred_window="end"
        )
        assert res_end["durations"][0]["verified_best"]["date"] == "2027-09-24"
        assert res_end["durations"][0]["verified_best"]["return_date"] == "2027-10-08"
        assert res_end["price_ranges"][2]["selected"] is True
        assert res_end["price_ranges"][0]["selected"] is False


def test_febuary_typo_month_parsing_leap_and_non_leap() -> None:
    non_leap = ff._resolve_search_window(
        {"origin": "YYC", "destination": "KTM", "date": "Febuary", "trip_type": "one_way"},
        today=datetime(2027, 1, 15),
    )
    assert non_leap["kind"] == "range"
    assert non_leap["window_start"] == "2027-02-01"
    assert non_leap["window_end"] == "2027-02-28"

    leap = ff._resolve_search_window(
        {"origin": "YYC", "destination": "KTM", "date": "Febuary", "trip_type": "one_way"},
        today=datetime(2027, 11, 1),
    )
    assert leap["kind"] == "range"
    assert leap["window_start"] == "2028-02-01"
    assert leap["window_end"] == "2028-02-29"

    buckets_leap = fp.build_price_ranges_from_daily_fares(
        {"2028-02-29": 1400}, "2028-02-01", "2028-02-29", trip_days=None, preferred_window="end"
    )
    assert buckets_leap[2]["end_date"] == "2028-02-29"
    assert buckets_leap[2]["best_date"] == "2028-02-29"


def test_empty_preferred_bucket_falls_back_to_overall_cheapest(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "calendar": [
                    {"departure": "2027-09-04", "price": 1200},
                    {"departure": "2027-09-25", "price": 1380},
                ]
            },
        )

    ledger = _make_ledger(tmp_path / "empty_mid")
    with fp.SerpApiFlightProvider("test-serpapi-key-xyz", ledger=ledger, transport=httpx.MockTransport(handler)) as prov:
        res = prov.scan_range(
            "YYC", "KTM", "2027-09-01", "2027-09-30", durations=[14], trip_type="round_trip", preferred_window="mid"
        )

    assert res["status"] == "success"
    buckets = {b["bucket"]: b for b in res["price_ranges"]}
    assert buckets["mid"]["selected"] is True
    assert buckets["mid"]["min_price"] is None
    assert buckets["mid"]["max_price"] is None
    assert buckets["mid"]["best_date"] is None
    assert buckets["mid"]["best_return_date"] is None

    # Safely falls back to overall cheapest (2027-09-04 at $1200)
    vb = res["durations"][0]["verified_best"]
    assert vb["date"] == "2027-09-04"
    assert vb["price_int"] == 1200
    assert ledger.get_status()["used"] == 1
