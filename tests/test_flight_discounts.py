"""Unit tests for actions/flight_discounts.py and config travel preferences."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import config as app_config
from actions import flight_discounts as fd
from actions import flight_finder as ff


def test_match_flight_discounts_multi_carrier_parsing_and_dedup() -> None:
    offers = fd.match_flight_discounts(
        [
            "Qatar Airways and Air Canada",
            "Lufthansa, SWISS / Austrian",
            "QR + EK",
            "Qatar Airways",
        ],
        profile={"student": True, "card_programs": [], "show_web_coupon_links": True},
    )
    program_names = [o["program_name"] for o in offers]
    assert program_names.count("Qatar Airways Student Club") == 1
    assert program_names.count("Lufthansa Group Student Fares") == 1
    assert "Emirates Student Offer" in program_names
    assert "Air Canada Student Offers & Flight Pass" in program_names
    assert all(fd.is_safe_discount_url(o["official_url"]) for o in offers)
    assert all(o["web_lookup_url"] and fd.is_safe_discount_url(o["web_lookup_url"]) for o in offers)
    assert all(o["coupon_lookup_url"] == o["web_lookup_url"] for o in offers)


def test_match_flight_discounts_student_and_card_program_ranking() -> None:
    # Student=True + Aeroplan: student offers rank before card_perk
    student_offers = fd.match_flight_discounts(
        ["Air Canada", "Emirates"],
        profile={"student": True, "card_programs": ["aeroplan"], "show_web_coupon_links": True},
    )
    categories = [o["category"] for o in student_offers]
    assert categories[0] == "student"
    assert "card_perk" in categories
    assert categories.index("student") < categories.index("card_perk")
    assert all(o["eligible_highlight"] is True for o in student_offers)

    # Student=False + Amex MR: matching card_perk ranks first; student offers are not highlighted
    card_offers = fd.match_flight_discounts(
        ["Air Canada", "Emirates"],
        profile={"student": False, "card_programs": ["amex_mr"], "show_web_coupon_links": False},
    )
    assert card_offers[0]["category"] == "card_perk"
    assert card_offers[0]["eligible_highlight"] is True
    assert all(o["web_lookup_url"] is None for o in card_offers)
    assert all(o["coupon_lookup_url"] is None for o in card_offers)
    student_rows = [o for o in card_offers if o["category"] == "student"]
    assert student_rows and all(o["eligible_highlight"] is False for o in student_rows)

    # Student=False + no cards: card_perk omitted
    no_card_offers = fd.match_flight_discounts(
        ["Air Canada"],
        profile={"student": False, "card_programs": []},
    )
    assert all(o["category"] != "card_perk" for o in no_card_offers)


def test_discount_url_strict_https_domain_allowlist() -> None:
    assert fd.is_safe_discount_url("https://www.qatarairways.com/en/Privilege-Club/student-club-join-now.html")
    assert fd.is_safe_discount_url("https://simplycodes.com/store/emirates")

    unsafe_urls = [
        "http://www.qatarairways.com/en/student",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "https://user:pass@www.qatarairways.com/en/student",
        "https://qatarairways.com.evil.example/en/student",
        "https://evil-emirates.com/student",
        "ftp://www.aircanada.com/file",
        "",
    ]
    for bad in unsafe_urls:
        assert fd.is_safe_discount_url(bad) is False, f"Expected unsafe URL to be rejected: {bad}"


def test_format_discounts_spoken_and_report_section() -> None:
    assert fd.format_discounts_spoken([]) == ""

    offers = fd.match_flight_discounts(
        ["Emirates", "Qatar Airways", "Turkish Airlines"],
        profile={"student": True},
    )
    spoken_one = fd.format_discounts_spoken(offers[:1], max_items=2)
    assert "Verified discount available:" in spoken_one
    assert "promo code STUDENT" in spoken_one

    spoken_two = fd.format_discounts_spoken(offers, max_items=2)
    assert "Verified discounts available:" in spoken_two
    assert "Emirates Student Offer" in spoken_two
    assert "Qatar Airways Student Club" in spoken_two
    assert "Turkish Airlines" not in spoken_two

    report = ff._format_text_report(
        outbound=[
            {
                "airline": "Emirates",
                "departure": "10:00 AM",
                "arrival": "8:00 AM",
                "duration": "14 hr",
                "stops": 1,
                "price": "$1550",
                "currency": "CAD",
            }
        ],
        returning=[],
        origin="YYC",
        destination="KTM",
        date="2027-09-01",
        return_date=None,
        page_url="https://www.google.ca/travel/flights?q=test",
        discounts=offers[:2],
    )
    assert "VERIFIED AIRLINE DISCOUNTS:" in report
    assert "[Promo: STUDENT]" in report
    assert "Official: https://www.emirates.com/" in report
    assert "Coupons : https://simplycodes.com/store/emirates" in report


def test_travel_prefs_defaults_atomic_save_corrupt_recovery_and_pii_strip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefs_path = tmp_path / "travel_prefs.json"
    lock_path = tmp_path / ".travel_prefs.lock"
    monkeypatch.setattr(app_config, "_TRAVEL_PREFS_PATH", prefs_path)
    monkeypatch.setattr(app_config, "_TRAVEL_PREFS_LOCK_PATH", lock_path)

    # Defaults when file does not exist
    assert app_config.get_travel_prefs() == {
        "student": False,
        "card_programs": [],
        "show_web_coupon_links": True,
    }

    # Atomic save + PII stripping + deduplication
    saved = app_config.save_travel_prefs(
        student=True,
        card_programs=["aeroplan", "aeroplan", " amex_mr ", ""],
        show_web_coupon_links=False,
        passport_number="AB123456",
        email="user@example.com",
    )
    assert saved == {
        "student": True,
        "card_programs": ["aeroplan", "amex_mr"],
        "show_web_coupon_links": False,
    }
    raw_disk = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert set(raw_disk.keys()) == {"student", "card_programs", "show_web_coupon_links"}
    assert "passport_number" not in raw_disk
    assert "email" not in raw_disk

    # Dict-style update also strips unexpected PII keys
    updated = app_config.save_travel_prefs({"student": False, "ssn": "123-45-6789"})
    assert updated["student"] is False
    assert "ssn" not in json.loads(prefs_path.read_text(encoding="utf-8"))

    # Corrupt JSON recovers cleanly to defaults
    prefs_path.write_text("{broken json", encoding="utf-8")
    assert app_config.get_travel_prefs() == {
        "student": False,
        "card_programs": [],
        "show_web_coupon_links": True,
    }


def test_spoken_empty_summary_and_travel_prefs_case_dedup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import config as app_config

    spoken = fd.format_discounts_spoken([{"program_name": "Emirates Student", "promo_code": "STUDENT", "summary": ""}])
    assert ": ." not in spoken
    assert "promo code STUDENT" in spoken

    monkeypatch.setattr(app_config, "_TRAVEL_PREFS_PATH", tmp_path / "travel_prefs.json")
    monkeypatch.setattr(app_config, "_TRAVEL_PREFS_LOCK_PATH", tmp_path / ".travel_prefs.lock")
    app_config.save_travel_prefs(student=True, card_programs=["Aeroplan", "aeroplan"])
    # Passing dict with None values must preserve existing student=True
    preserved = app_config.save_travel_prefs({"student": None, "card_programs": ["Aeroplan", "aeroplan", "AMEX_MR"]})
    assert preserved["student"] is True
    assert preserved["card_programs"] == ["Aeroplan", "AMEX_MR"]


def test_non_catalog_carrier_coupon_lookup_and_adversarial_inputs() -> None:
    westjet = fd.match_flight_discounts(
        ["WestJet"],
        profile={"show_web_coupon_links": True},
    )
    assert len(westjet) == 1
    assert westjet[0]["carrier"] == "WestJet"
    assert westjet[0]["category"] == "coupon_lookup"
    assert westjet[0]["official_url"] is None
    assert westjet[0]["coupon_lookup_url"] == "https://simplycodes.com/store/westjet"
    assert westjet[0]["web_lookup_url"] == westjet[0]["coupon_lookup_url"]
    assert fd.is_safe_discount_url(westjet[0]["coupon_lookup_url"])

    china_southern = fd.match_flight_discounts(
        ["China Southern", "Flair Airlines", "WestJet"],
        profile={"show_web_coupon_links": True},
    )
    urls = [o["coupon_lookup_url"] for o in china_southern]
    assert urls == [
        "https://simplycodes.com/store/china-southern",
        "https://simplycodes.com/store/flair-airlines",
        "https://simplycodes.com/store/westjet",
    ]
    assert all(o["official_url"] is None and fd.is_safe_discount_url(o["coupon_lookup_url"]) for o in china_southern)

    # show_web_coupon_links=False omits external lookup links for non-catalog carriers
    disabled = fd.match_flight_discounts(
        ["WestJet", "China Southern"],
        profile={"show_web_coupon_links": False},
    )
    assert disabled == []

    # Placeholders produce no fallback coupon lookups
    placeholders = fd.match_flight_discounts(
        ["Available airline", "Unknown", "Multiple airlines", "x"],
        profile={"show_web_coupon_links": True},
    )
    assert placeholders == []

    # Adversarial inputs must never emit non-allowlisted URLs or unsafe schemes
    for bad_input in (
        ["https://evil.com"],
        ["WestJet/../evil"],
        ["user:pass@evil.com"],
        ["http://simplycodes.com/store/westjet"],
    ):
        result = fd.match_flight_discounts(bad_input, profile={"show_web_coupon_links": True})
        assert result == []
        for item in result:
            if item.get("official_url") is not None:
                assert fd.is_safe_discount_url(item["official_url"])
            if item.get("coupon_lookup_url") is not None:
                assert fd.is_safe_discount_url(item["coupon_lookup_url"])

    # Spoken formatting handles coupon_lookup entries without promo codes cleanly
    spoken_lookup = fd.format_discounts_spoken(westjet)
    assert spoken_lookup == "Coupon lookup available: WestJet coupons on SimplyCodes."
