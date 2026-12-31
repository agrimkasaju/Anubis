"""Offline, deterministic airline discount & card-perk matcher.

Pure module: zero outbound HTTP, zero cookies, zero secrets.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

ALLOWED_DISCOUNT_DOMAINS: frozenset[str] = frozenset(
    {
        "www.qatarairways.com",
        "qatarairways.com",
        "www.emirates.com",
        "emirates.com",
        "www.turkishairlines.com",
        "turkishairlines.com",
        "www.aircanada.com",
        "aircanada.com",
        "www.lufthansa.com",
        "lufthansa.com",
        "www.swiss.com",
        "swiss.com",
        "www.austrian.com",
        "austrian.com",
        "www.etihad.com",
        "etihad.com",
        "www.britishairways.com",
        "britishairways.com",
        "simplycodes.com",
        "www.simplycodes.com",
    }
)

_CARRIER_SPLIT_RE = re.compile(r"\s*(?:,|/|&|\+|\band\b|;|\||·|•)\s*", re.IGNORECASE)
_SUSPICIOUS_URL_TOKEN_RE = re.compile(r"(?:://|\.\.|@|:|\\|\?|#|\bhttps?\b)", re.IGNORECASE)
_PLACEHOLDER_CARRIERS: frozenset[str] = frozenset(
    {
        "available airline",
        "available airlines",
        "unknown",
        "unknown airline",
        "multiple airlines",
        "multiple",
        "various",
        "various airlines",
        "n/a",
        "na",
        "none",
        "tbd",
        "any",
        "any airline",
        "other",
    }
)

_LUFTHANSA_GROUP_STUDENT_PROGRAM: dict[str, Any] = {
    "carrier": "Lufthansa Group",
    "program_name": "Lufthansa Group Student Fares",
    "category": "student",
    "promo_code": None,
    "summary": "Up to 15% off select intercontinental fares plus an extra checked bag via SheerID/UNiDAYS.",
    "eligibility": "Verified students via SheerID or UNiDAYS (Lufthansa, SWISS, Austrian).",
    "official_url": "https://www.lufthansa.com/ca/en/student-fares",
    "simplycodes_slug": "lufthansa",
}

AIRLINE_DISCOUNT_CATALOG: dict[str, list[dict[str, Any]]] = {
    "qatar": [
        {
            "carrier": "Qatar Airways",
            "program_name": "Qatar Airways Student Club",
            "category": "student",
            "promo_code": None,
            "summary": "Progressive 10%/15%/20% off fares, +10 kg or 1 extra baggage piece, and complimentary Super Wi-Fi.",
            "eligibility": "Ages 18-31 enrolled in Privilege Club Student Club.",
            "official_url": "https://www.qatarairways.com/en/Privilege-Club/student-club-join-now.html",
            "simplycodes_slug": "qatar-airways",
        },
    ],
    "emirates": [
        {
            "carrier": "Emirates",
            "program_name": "Emirates Student Offer",
            "category": "student",
            "promo_code": "STUDENT",
            "summary": "Up to 10% off Economy, 5% off Premium Economy/Business, plus +10 kg or 1 extra piece.",
            "eligibility": "Ages 16-31 with valid student ID and Emirates Skywards membership.",
            "official_url": "https://www.emirates.com/english/special-offers/student-special-fares/",
            "simplycodes_slug": "emirates",
        },
    ],
    "turkish": [
        {
            "carrier": "Turkish Airlines",
            "program_name": "Turkish Airlines Miles&Smiles Student",
            "category": "student",
            "promo_code": None,
            "summary": "Up to 15% off international / 20% off domestic fares and up to 40 kg baggage on select routes.",
            "eligibility": "Ages 12-34 with verified Miles&Smiles Student account.",
            "official_url": "https://www.turkishairlines.com/en-int/student/",
            "simplycodes_slug": "turkish-airlines",
        },
    ],
    "air canada": [
        {
            "carrier": "Air Canada",
            "program_name": "Air Canada Student Offers & Flight Pass",
            "category": "student",
            "promo_code": None,
            "summary": "Student flight passes plus seasonal student baggage and flexible change offers.",
            "eligibility": "Eligible post-secondary students booking directly with Air Canada.",
            "official_url": "https://www.aircanada.com/ca/en/aco/home/book/special-offers.html",
            "simplycodes_slug": "air-canada",
        },
        {
            "carrier": "Air Canada",
            "program_name": "Aeroplan & Amex MR Partner Perks",
            "category": "card_perk",
            "card_program": "aeroplan",
            "card_programs": ("aeroplan", "amex_mr"),
            "promo_code": None,
            "summary": "Redeem Aeroplan points (1:1 Amex MR transfer) and get free first checked bag on eligible Aeroplan cards.",
            "eligibility": "Aeroplan or Amex Membership Rewards cardholders.",
            "official_url": "https://www.aircanada.com/ca/en/aco/home/aeroplan.html",
            "simplycodes_slug": "air-canada",
        },
    ],
    "lufthansa": [_LUFTHANSA_GROUP_STUDENT_PROGRAM],
    "swiss": [_LUFTHANSA_GROUP_STUDENT_PROGRAM],
    "austrian": [_LUFTHANSA_GROUP_STUDENT_PROGRAM],
}

_IATA_ALIASES: dict[str, str] = {
    "qr": "qatar",
    "ek": "emirates",
    "tk": "turkish",
    "ac": "air canada",
    "lh": "lufthansa",
    "lx": "swiss",
    "os": "austrian",
}


def is_safe_discount_url(url: str) -> bool:
    """Validate that a discount URL uses HTTPS, has no userinfo, and points to an allowlisted host."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    return host in ALLOWED_DISCOUNT_DOMAINS


def _split_clean_carriers(airlines: list[str]) -> list[str]:
    """Split multi-carrier strings into whitespace-normalized segments, dropping URL-like inputs."""
    segments: list[str] = []
    for raw in airlines or []:
        if not raw or not isinstance(raw, str):
            continue
        # Reject suspicious/URL-like strings before '/' splitting can strip scheme or traversal prefixes.
        if _SUSPICIOUS_URL_TOKEN_RE.search(raw):
            continue
        for part in _CARRIER_SPLIT_RE.split(raw):
            cleaned = " ".join(part.strip().split())
            if cleaned:
                segments.append(cleaned)
    return segments


def _split_and_normalize_carriers(airlines: list[str]) -> list[str]:
    """Split multi-carrier strings into normalized lowercase segments."""
    return [seg.lower() for seg in _split_clean_carriers(airlines)]


def _is_valid_fallback_carrier(segment: str) -> tuple[bool, str]:
    """Validate and slugify a non-catalog carrier segment for SimplyCodes lookup."""
    lowered = segment.lower()
    if lowered in _PLACEHOLDER_CARRIERS:
        return False, ""
    if any(tok in lowered for tok in ("http", "https", "..", "/", "@", ":")):
        return False, ""
    slug = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    if not slug or len(slug) < 2:
        return False, ""
    return True, slug


def _match_catalog_keys(segment: str) -> list[str]:
    """Match a single normalized carrier segment to catalog keys."""
    matched: list[str] = []
    compact = segment.replace(" ", "")
    for key in AIRLINE_DISCOUNT_CATALOG:
        if key in segment or key.replace(" ", "") in compact:
            matched.append(key)
    if not matched and segment in _IATA_ALIASES:
        matched.append(_IATA_ALIASES[segment])
    return matched


def _entry_card_programs(entry: dict[str, Any]) -> set[str]:
    programs: set[str] = set()
    primary = entry.get("card_program")
    if isinstance(primary, str) and primary.strip():
        programs.add(primary.strip().lower())
    extra = entry.get("card_programs")
    if isinstance(extra, (list, tuple, set, frozenset)):
        for item in extra:
            if isinstance(item, str) and item.strip():
                programs.add(item.strip().lower())
    return programs


def match_flight_discounts(
    airlines: list[str],
    profile: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Match verified airline discount & card-perk programs for the given carrier strings."""
    prof = profile or {}
    is_student = bool(prof.get("student", False))
    raw_cards = prof.get("card_programs") or []
    user_cards: set[str] = {
        str(c).strip().lower() for c in raw_cards if isinstance(c, str) and c.strip()
    }
    show_web_coupon_links = bool(prof.get("show_web_coupon_links", True))

    raw_segments = _split_clean_carriers(airlines)
    matched_keys: list[str] = []
    seen_keys: set[str] = set()
    unmatched_segments: list[str] = []
    for seg in raw_segments:
        seg_matches = _match_catalog_keys(seg.lower())
        if seg_matches:
            for key in seg_matches:
                if key not in seen_keys:
                    seen_keys.add(key)
                    matched_keys.append(key)
        else:
            unmatched_segments.append(seg)

    candidates: list[tuple[int, int, dict[str, Any]]] = []
    seen_programs: set[tuple[str, str]] = set()
    order_idx = 0

    for key in matched_keys:
        for entry in AIRLINE_DISCOUNT_CATALOG.get(key, []):
            category = str(entry.get("category") or "general")
            card_match = False
            if category == "card_perk":
                entry_cards = _entry_card_programs(entry)
                card_match = bool(user_cards & entry_cards)
                if not card_match:
                    continue

            raw_official_url = entry.get("official_url")
            official_url: str | None = str(raw_official_url) if raw_official_url is not None else None

            web_lookup_url: str | None = None
            slug = entry.get("simplycodes_slug")
            if show_web_coupon_links and isinstance(slug, str) and slug.strip():
                candidate_lookup = f"https://simplycodes.com/store/{slug.strip()}"
                if is_safe_discount_url(candidate_lookup):
                    web_lookup_url = candidate_lookup
            coupon_lookup_url = web_lookup_url

            if official_url is not None:
                if not is_safe_discount_url(official_url):
                    continue
            elif not (coupon_lookup_url and is_safe_discount_url(coupon_lookup_url)):
                continue

            dedup_key = (str(entry["carrier"]).lower(), str(entry["program_name"]).lower())
            if dedup_key in seen_programs:
                continue
            seen_programs.add(dedup_key)

            if is_student:
                # Student offers rank first when profile.student is True.
                rank = 0 if category == "student" else (1 if card_match else 2)
                eligible_highlight = category == "student" or card_match
            else:
                # Matching card perks / general offers rank ahead of student-only offers.
                rank = 0 if card_match else (1 if category != "student" else 2)
                eligible_highlight = card_match or category not in ("student", "card_perk")

            item: dict[str, Any] = {
                "carrier": entry["carrier"],
                "program_name": entry["program_name"],
                "category": category,
                "promo_code": entry.get("promo_code"),
                "summary": entry["summary"],
                "eligibility": entry["eligibility"],
                "official_url": official_url,
                "web_lookup_url": web_lookup_url,
                "coupon_lookup_url": coupon_lookup_url,
                "eligible_highlight": eligible_highlight,
            }
            candidates.append((rank, order_idx, item))
            order_idx += 1

    if show_web_coupon_links:
        seen_fallback_slugs: set[str] = set()
        for seg in unmatched_segments:
            valid_seg, slug = _is_valid_fallback_carrier(seg)
            if not valid_seg or slug in seen_fallback_slugs:
                continue
            lookup_url = f"https://simplycodes.com/store/{slug}"
            if not is_safe_discount_url(lookup_url):
                continue
            seen_fallback_slugs.add(slug)

            fallback_item: dict[str, Any] = {
                "carrier": seg,
                "program_name": f"{seg} Coupon Lookup",
                "category": "coupon_lookup",
                "promo_code": None,
                "summary": f"Check verified community promo codes for {seg} on SimplyCodes.",
                "eligibility": "Public / seasonal promo codes (verify at checkout)",
                "official_url": None,
                "web_lookup_url": lookup_url,
                "coupon_lookup_url": lookup_url,
                "eligible_highlight": False,
            }
            candidates.append((3, order_idx, fallback_item))
            order_idx += 1

    candidates.sort(key=lambda row: (row[0], row[1]))
    return [row[2] for row in candidates]


def format_discounts_spoken(offers: list[dict[str, Any]], max_items: int = 2) -> str:
    """Format up to max_items discount offers into a concise spoken summary."""
    if not offers or max_items <= 0:
        return ""

    selected = offers[:max_items]
    parts: list[str] = []
    all_coupon_lookup = True
    for offer in selected:
        category = str(offer.get("category") or "").strip().lower()
        name = str(offer.get("program_name") or offer.get("carrier") or "Airline offer").strip()
        carrier = str(offer.get("carrier") or name).strip()
        summary = str(offer.get("summary") or "").strip().rstrip(".")
        promo = str(offer.get("promo_code") or "").strip()

        if category != "coupon_lookup":
            all_coupon_lookup = False

        if promo and summary:
            parts.append(f"{name} with promo code {promo}: {summary}")
        elif promo:
            parts.append(f"{name} with promo code {promo}")
        elif category == "coupon_lookup":
            parts.append(f"{carrier} coupons on SimplyCodes")
        elif summary:
            parts.append(f"{name}: {summary}")
        else:
            parts.append(name)

    if all_coupon_lookup:
        if len(parts) == 1:
            return f"Coupon lookup available: {parts[0]}."
        return f"Coupon lookups available: {'; '.join(parts)}."
    if len(parts) == 1:
        return f"Verified discount available: {parts[0]}."
    return f"Verified discounts available: {'; '.join(parts)}."
