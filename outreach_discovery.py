"""
Applied-Job Contact & Email Discovery via local `agy` CLI.

Runs `agy` in an isolated empty sandbox directory with `--effort low` and
`--disable-slash-commands` to minimize token consumption while using native
`search_web` to discover up to 4 real contacts and 1-2 corporate emails.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import urllib.request
from pathlib import Path
from typing import Any

SANDBOX_DIR = Path("/tmp/anubis_outreach_sandbox")
SCHEMA_FILE = Path("/tmp/anubis_contact_schema.json")
CONV_ID_FILE = Path.home() / ".anubis_outreach_conversation_id"

_AGY_SEMAPHORE = threading.BoundedSemaphore(2)

_LINKEDIN_IN_RE = re.compile(
    r"^https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/([A-Za-z0-9_%-]+)/?(?:\?.*)?$",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_DOMAIN_RE = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,}$")

_CONTACT_SCHEMA = {
    "type": "object",
    "properties": {
        "company_domain": {"type": "string"},
        "public_emails": {
            "type": "array",
            "items": {"type": "string"},
        },
        "contacts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "role_title": {"type": "string"},
                    "category": {
                        "type": "string",
                        "enum": ["recruiter", "hiring_manager", "engineer"],
                    },
                    "location": {"type": "string"},
                    "linkedin_url": {"type": "string"},
                    "match_hook": {"type": "string"},
                },
                "required": ["name", "role_title", "category"],
            },
        },
    },
    "required": ["company_domain", "public_emails", "contacts"],
}


class OutreachDiscoveryError(RuntimeError):
    """Base error for contact discovery with an HTTP status mapping."""

    def __init__(self, message: str, status_code: int = 502, code: str = "discovery_failed"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def find_agy_binary() -> str | None:
    """Locate the `agy` CLI executable."""
    env_bin = os.getenv("ANUBIS_AGY_BIN") or os.getenv("ANTIGRAVITY_BIN")
    if env_bin and (shutil.which(env_bin) or (Path(env_bin).is_file() and os.access(env_bin, os.X_OK))):
        return env_bin

    which_bin = shutil.which("agy")
    if which_bin:
        return which_bin

    for candidate in (
        Path.home() / ".local" / "bin" / "agy",
        Path.home() / "bin" / "agy",
        Path("/usr/local/bin/agy"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _ensure_sandbox_and_schema() -> None:
    """Create an empty sandbox cwd and external JSON schema file for agy."""
    SANDBOX_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SANDBOX_DIR, 0o700)
    SCHEMA_FILE.write_text(json.dumps(_CONTACT_SCHEMA), encoding="utf-8")


def _clean_env() -> dict[str, str]:
    """Build minimal environment preserving OAuth/config paths without ANSI noise."""
    env = {}
    for key in ("HOME", "PATH", "USER", "LOGNAME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "SSL_CERT_FILE"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    env["NO_COLOR"] = "1"
    env["CI"] = "1"
    return env


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else text


def unwrap_agy_json(stdout: str) -> dict[str, Any]:
    """Defensively extract the structured JSON payload from `agy --output-format json`."""
    raw = (stdout or "").strip()
    if not raw:
        raise OutreachDiscoveryError("Empty response from agy CLI.", status_code=502, code="empty_agy_output")

    try:
        outer = json.loads(raw)
    except json.JSONDecodeError:
        try:
            outer = json.loads(_strip_json_fences(raw))
        except json.JSONDecodeError as exc:
            raise OutreachDiscoveryError(f"Invalid JSON from agy: {exc}", status_code=502, code="invalid_agy_json") from exc

    if isinstance(outer, dict) and "contacts" in outer:
        return outer

    if isinstance(outer, dict):
        for key in ("structured_output", "result", "response", "output", "text"):
            candidate = outer.get(key)
            if isinstance(candidate, dict) and "contacts" in candidate:
                return candidate
            if isinstance(candidate, str) and candidate.strip():
                try:
                    parsed = json.loads(_strip_json_fences(candidate))
                    if isinstance(parsed, dict) and "contacts" in parsed:
                        return parsed
                except json.JSONDecodeError:
                    continue

    raise OutreachDiscoveryError(
        "agy response did not contain the expected contacts schema.",
        status_code=502,
        code="missing_contacts_payload",
    )


def canonicalize_linkedin_url(url: str) -> str | None:
    """Validate and normalize a LinkedIn `/in/<slug>` URL; return None if invalid."""
    match = _LINKEDIN_IN_RE.match((url or "").strip())
    if not match:
        return None
    slug = match.group(1).strip("/")
    if not slug or len(slug) < 2:
        return None
    return f"https://www.linkedin.com/in/{slug}"


def has_valid_mx(domain: str) -> bool:
    """Verify domain mail capability via `dig +short MX` with socket fallback."""
    clean_domain = (domain or "").strip().lower().lstrip("@")
    if not _DOMAIN_RE.match(clean_domain):
        return False

    dig_bin = shutil.which("dig")
    if dig_bin:
        try:
            res = subprocess.run(
                [dig_bin, "+time=2", "+tries=1", "+short", "MX", clean_domain],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return bool((res.stdout or "").strip())
        except Exception:
            return False

    try:
        socket.getaddrinfo(clean_domain, None)
        return True
    except socket.gaierror:
        return False


def _normalize_domain(raw_domain: str, apply_url: str = "") -> str | None:
    cand = (raw_domain or "").strip().lower().lstrip("@")
    cand = re.sub(r"^https?://", "", cand).split("/")[0]
    if cand.startswith("www."):
        cand = cand[4:]
    if _DOMAIN_RE.match(cand):
        return cand

    if apply_url and apply_url != "N/A":
        host = re.sub(r"^https?://", "", apply_url.strip().lower()).split("/")[0]
        if host.startswith("www."):
            host = host[4:]
        skip_hosts = ("greenhouse.io", "lever.co", "ashbyhq.com", "workday.com", "myworkdayjobs.com", "icims.com")
        if _DOMAIN_RE.match(host) and not any(host.endswith(s) for s in skip_hosts):
            return host
    return None


_IGNORED_EMAIL_LOCAL_PARTS = (
    "stop-spoofing",
    "abuse",
    "phishing",
    "privacy",
    "legal",
    "security",
    "noreply",
    "no-reply",
    "donotreply",
    "postmaster",
    "dmca",
    "press",
    "media",
    "support",
)


_NAME_SUFFIX_TOKENS = {
    "phd", "ph.d", "md", "mba", "ms", "ma", "bs", "ba", "pe", "cpa", "cfa",
    "jr", "sr", "ii", "iii", "iv", "esq",
}


def _clean_person_name_parts(name: str) -> list[str]:
    """Extract alphabetic name parts, stripping credentials like PhD or Jr."""
    raw_tokens = re.split(r"[\s,]+", (name or "").strip())
    parts: list[str] = []
    for tok in raw_tokens:
        cleaned = re.sub(r"[^a-z]", "", tok.lower())
        if not cleaned or cleaned in _NAME_SUFFIX_TOKENS:
            continue
        parts.append(cleaned)
    return parts


def _build_emails(
    company_domain: str | None,
    raw_public_emails: list[str],
    contacts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return up to 2 verified public or MX-checked pattern-inferred emails."""
    emails: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw in raw_public_emails or []:
        addr = (raw or "").strip().lower()
        local_part = addr.split("@", 1)[0] if "@" in addr else ""
        if (
            _EMAIL_RE.match(addr)
            and addr not in seen
            and not any(bad in local_part for bad in _IGNORED_EMAIL_LOCAL_PARTS)
        ):
            seen.add(addr)
            emails.append({
                "email": addr,
                "confidence": "publicly_listed",
                "note": "Found verbatim in public search results",
            })
        if len(emails) >= 2:
            break

    mx_ok = bool(company_domain and has_valid_mx(company_domain))

    # Attach inferred first.last email to the top recruiter if domain MX is valid
    if mx_ok and company_domain:
        recruiter = next((c for c in contacts if c.get("category") == "recruiter"), contacts[0] if contacts else None)
        if recruiter:
            parts = _clean_person_name_parts(recruiter.get("name") or "")
            if len(parts) >= 2 and len(parts[0]) >= 2 and len(parts[-1]) >= 2:
                guessed = f"{parts[0]}.{parts[-1]}@{company_domain}"
                recruiter["email"] = guessed
                recruiter["email_confidence"] = "pattern_inferred"
                if len(emails) < 2 and guessed not in seen:
                    seen.add(guessed)
                    emails.append({
                        "email": guessed,
                        "confidence": "pattern_inferred",
                        "note": f"Pattern guess for {recruiter['name']} (MX valid)",
                    })

        for fallback_prefix in ("recruiting", "careers"):
            if len(emails) >= 2:
                break
            fallback_addr = f"{fallback_prefix}@{company_domain}"
            if fallback_addr not in seen:
                seen.add(fallback_addr)
                emails.append({
                    "email": fallback_addr,
                    "confidence": "pattern_inferred",
                    "note": "Common recruiting alias (MX valid)",
                })

    return emails[:2]


_NON_PERSON_WORDS = {
    "team", "department", "division", "office", "placeholder", "unknown",
    "anonymous", "hiring", "careers", "acquisition", "recruiting", "recruitment",
    "operations", "relations", "systems", "infrastructure", "group",
}
_ROLE_PLACEHOLDER_WORDS = {
    "manager", "engineer", "engineering", "recruiter", "director",
    "staff", "senior", "talent", "university", "campus", "software",
    "people", "lead", "principal", "architect", "developer",
}


def _is_valid_person_name(name: str) -> bool:
    """Reject placeholder titles, team names, and initial-only last names like 'David A.'."""
    stripped = (name or "").strip()
    if not stripped or len(stripped) < 4:
        return False

    raw_tokens = [t for t in re.split(r"[\s,]+", stripped) if t]
    meaningful: list[str] = []
    for tok in raw_tokens:
        alpha = re.sub(r"[^A-Za-z]", "", tok)
        if not alpha or alpha.lower() in _NAME_SUFFIX_TOKENS:
            continue
        meaningful.append(alpha)

    if len(meaningful) < 2:
        return False
    if len(meaningful[0]) < 2 or len(meaningful[-1]) < 2:
        return False
    low_tokens = [tok.lower() for tok in meaningful]
    if any(tok in _NON_PERSON_WORDS for tok in low_tokens):
        return False
    role_word_hits = sum(1 for tok in low_tokens if tok in _ROLE_PLACEHOLDER_WORDS)
    if role_word_hits >= 2 or (len(low_tokens) >= 3 and role_word_hits >= 1):
        return False
    return True


_SALES_GTM_PATTERNS = (
    r"\bsales\b", r"\baccount executive\b", r"\bae\b", r"\bsdr\b", r"\bbdr\b",
    r"\bcro\b", r"\bchief revenue\b", r"\brevenue\b", r"\bgtm\b", r"\bgo-to-market\b",
    r"\bbusiness development\b", r"\bpartnerships\b", r"\bpre-sales\b", r"\bpost-sales\b",
    r"\bfield engineer\b", r"\bsolutions? engineering\b", r"\bsales engineering\b",
    r"\bmarketing\b", r"\bcustomer success\b", r"\bsolutions consultant\b",
)
_FINANCE_LEGAL_PATTERNS = (
    r"\bcfo\b", r"\bchief financial\b", r"\bfinance\b", r"\bfinancial\b",
    r"\baccounting\b", r"\baccountant\b", r"\bcontroller\b", r"\blegal\b",
    r"\bcounsel\b", r"\battorney\b", r"\bparalegal\b",
)
_SUPPORT_PATTERNS = (
    r"\btechnical support\b", r"\bproduct support\b", r"\bcustomer support\b",
    r"\bsupport engineer\b",
)
_ALWAYS_EXCLUDED_PATTERNS = (
    r"\bintern\b", r"\binternship\b", r"\bco-op\b", r"\bcoop\b", r"\bstudent\b",
    r"\btrainee\b", r"\bapprentice\b", r"\bboard of directors\b",
    r"\bindependent director\b", r"\bchairman\b", r"\badviser\b", r"\badvisor\b",
    r"\bexecutive assistant\b", r"\badministrative assistant\b", r"\bchief operating\b", r"\bcoo\b",
)
_RELEVANT_DIRECTOR_WORDS = (
    "people", "talent", "recruiting", "recruitment", "human resources", "hr",
    "engineering", "software", "ai", "ml", "data", "research", "platform",
    "infrastructure", "security", "robotics", "hardware", "product",
    "university", "campus", "early career",
)


def _is_unrelated_role(role_title: str, target_title: str = "") -> bool:
    """Return True when candidate's role is unrelated to hiring or executing the target job."""
    role_low = (role_title or "").strip().lower()
    if not role_low:
        return True
    if any(re.search(pat, role_low) for pat in _ALWAYS_EXCLUDED_PATTERNS):
        return True

    target_low = (target_title or "").lower()
    if "field" not in target_low and not any(w in target_low for w in ("sales", "gtm", "account", "revenue", "business development", "partnerships", "customer success", "marketing", "solutions")):
        if any(re.search(pat, role_low) for pat in _SALES_GTM_PATTERNS):
            return True

    if not any(w in target_low for w in ("finance", "accounting", "legal", "counsel", "audit", "tax")):
        if any(re.search(pat, role_low) for pat in _FINANCE_LEGAL_PATTERNS):
            return True

    if not any(w in target_low for w in ("support", "helpdesk")):
        if any(re.search(pat, role_low) for pat in _SUPPORT_PATTERNS):
            return True

    if re.search(r"\bdirector\b", role_low) and not any(w in role_low for w in _RELEVANT_DIRECTOR_WORDS):
        return True

    if re.search(r"\b(ceo|chief executive officer)\b", role_low) and not any(w in role_low for w in ("cto", "engineering", "technical")):
        return True

    return False


_METRO_CLUSTERS = {
    "san francisco": (
        "san francisco", "bay area", "walnut creek", "oakland", "berkeley",
        "san mateo", "redwood city", "menlo park", "palo alto", "mountain view",
        "sunnyvale", "santa clara", "san jose", "fremont", "emeryville",
        "south san francisco", "burlingame", "san carlos",
    ),
    "new york": ("new york", "nyc", "brooklyn", "manhattan", "queens", "jersey city", "hoboken"),
    "seattle": ("seattle", "bellevue", "redmond", "kirkland"),
    "boston": ("boston", "cambridge", "somerville", "waltham"),
    "los angeles": ("los angeles", "santa monica", "pasadena", "culver city", "burbank", "irvine"),
    "austin": ("austin", "round rock"),
}

_US_STATE_NAMES = (
    "california", "washington", "new york", "texas", "massachusetts", "illinois",
    "colorado", "georgia", "virginia", "north carolina", "oregon", "arizona",
    "pennsylvania", "florida", "michigan", "utah", "new jersey", "maryland",
    "united states", "usa",
)
_CANADA_MARKERS = ("canada", "toronto", "vancouver", "ottawa", "montreal", "waterloo", "calgary")
_UNVERIFIED_LOC_VALUES = {"unknown", "unverified", "n/a", "none", "global", "anywhere"}


def _expand_target_metro(target_location: str) -> tuple[str, tuple[str, ...]]:
    """Return canonical city hint and metro keyword tuple for a target location."""
    raw = (target_location or "").strip().lower()
    first = raw.split(",")[0].strip()
    alias_map = {
        "sf": "san francisco",
        "bay area": "san francisco",
        "nyc": "new york",
        "la": "los angeles",
    }
    canon = alias_map.get(first, first)
    for hub, members in _METRO_CLUSTERS.items():
        if canon == hub or canon in members:
            return hub, members
    return canon, (canon,) if canon else ()


def _location_score(contact_loc: str, role_title: str, hook: str, target_location: str) -> int:
    """Score geographic alignment: target metro > same state/US > Canada/NA > unspecified."""
    combined = f"{contact_loc} {role_title} {hook}".lower()
    target_city, metro_terms = _expand_target_metro(target_location)
    if metro_terms and any(term and re.search(rf"\b{re.escape(term)}\b", combined) for term in metro_terms):
        return 100

    is_canada = any(re.search(rf"\b{re.escape(m)}\b", combined) for m in _CANADA_MARKERS)
    if is_canada:
        return 15

    # Check state match if target includes ', CA' / 'California' etc.
    t_low = (target_location or "").lower()
    if (", ca" in t_low or "california" in t_low or target_city == "san francisco") and (
        "california" in combined or re.search(r",\s*ca\b", combined)
    ):
        return 60

    if any(re.search(rf"\b{re.escape(m)}\b", combined) for m in _US_STATE_NAMES) or re.search(r",\s*[a-z]{2}\b", contact_loc.lower()):
        return 30
    return 0


def _score_candidate(
    item: dict[str, Any],
    target_title: str,
    target_location: str,
) -> int:
    """Compute ranking score combining location, persona tier, and domain alignment."""
    role = str(item.get("role_title") or "").lower()
    hook = str(item.get("match_hook") or "").lower()
    loc = str(item.get("location") or "").lower()
    cat = str(item.get("category") or "engineer").lower()

    score = _location_score(loc, role, hook, target_location)

    if cat == "recruiter":
        if any(k in role for k in ("university", "campus", "early career", "emerging talent", "technical recruiter")):
            score += 55
        else:
            score += 42
    elif cat == "hiring_manager":
        if any(k in role for k in ("engineering manager", "software development manager", "head of engineering", "vp of engineering", "vp engineering", "cto", "chief technology", "engineering director", "director of engineering")):
            score += 50
        else:
            score += 40
    else:
        if any(k in role for k in ("principal", "staff", "lead", "founding")):
            score += 40
        elif "senior" in role or "sr." in role:
            score += 35
        else:
            score += 25

    t_low = (target_title or "").lower()
    is_sw_target = any(k in t_low for k in ("software", "swe", "sde", "data", "ai", "ml", "backend", "full stack", "frontend", "platform", "infrastructure", "cloud", "robotics", "compiler"))
    is_hw_target = any(k in t_low for k in ("hardware", "asic", "silicon", "optical", "optics", "embedded", "firmware", "mechanical", "battery"))

    if is_sw_target and not is_hw_target:
        if any(k in role for k in ("software", "ai", "ml", "data", "platform", "infrastructure", "backend", "full stack", "frontend", "developer experience", "robotics")):
            score += 12
        if any(k in role for k in ("hardware", "optical", "optics", "mfg", "manufacturing", "mechanical", "asic", "silicon", "test engineer", "reliability/test")):
            score -= 25

    if canonicalize_linkedin_url(str(item.get("linkedin_url") or "")):
        score += 5
    if loc and loc not in _UNVERIFIED_LOC_VALUES:
        score += 3
    return score


def _post_process_payload(
    raw_data: dict[str, Any],
    company: str = "",
    location: str = "",
    apply_url: str = "",
) -> dict[str, Any]:
    """Validate names, roles, locations, LinkedIn URLs, rank by fit, and verify emails."""
    from urllib.parse import quote_plus

    domain = _normalize_domain(str(raw_data.get("company_domain") or ""), apply_url=apply_url)
    enforce_na = _is_north_america_target(location)
    has_target_loc = bool((location or "").strip()) and (location or "").strip().lower() not in (
        "n/a", "remote / specified", "anywhere", "all",
    )

    candidates: list[tuple[int, int, dict[str, Any]]] = []
    seen_keys: set[str] = set()
    for idx, item in enumerate(raw_data.get("contacts") or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        role_title = str(item.get("role_title") or "").strip()
        if not _is_valid_person_name(name) or _is_unrelated_role(role_title, raw_data.get("_target_title") or ""):
            continue

        contact_loc = str(item.get("location") or "").strip()
        if has_target_loc and contact_loc.lower() in _UNVERIFIED_LOC_VALUES:
            continue

        hook = str(item.get("match_hook") or "").strip()
        if contact_loc and contact_loc.lower() not in hook.lower() and contact_loc.lower() not in role_title.lower():
            hook = f"{hook} ({contact_loc})" if hook else contact_loc
        hook = hook[:90]

        if enforce_na:
            combined_text = f"{role_title} {hook} {contact_loc}".lower()
            if any(re.search(rf"\b{re.escape(m)}\b", combined_text) for m in _NON_NA_MARKERS):
                continue

        canon_url = canonicalize_linkedin_url(str(item.get("linkedin_url") or ""))
        if canon_url:
            dedupe_key = canon_url.rsplit("/", 1)[-1].lower()
        else:
            dedupe_key = re.sub(r"\s+", " ", name.lower())
            loc_kw = location.split(",")[0].strip() if location else ""
            kw = quote_plus(f"{name} {company} {loc_kw}".strip())
            canon_url = f"https://www.linkedin.com/search/results/people/?keywords={kw}"

        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        cat = str(item.get("category") or "recruiter").strip().lower()
        if cat not in ("recruiter", "hiring_manager", "engineer"):
            cat = "recruiter"

        cleaned = {
            "name": name,
            "role_title": role_title,
            "category": cat,
            "linkedin_url": canon_url,
            "match_hook": hook or None,
        }
        if contact_loc:
            cleaned["location"] = contact_loc

        score = _score_candidate(
            {**cleaned, "location": contact_loc},
            target_title=str(raw_data.get("_target_title") or ""),
            target_location=location,
        )
        candidates.append((score, -idx, cleaned))

    candidates.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
    valid_contacts = [c for _, _, c in candidates[:4]]

    outreach_emails = _build_emails(
        company_domain=domain,
        raw_public_emails=[str(e) for e in (raw_data.get("public_emails") or [])],
        contacts=valid_contacts,
    )

    return {
        "company_domain": domain,
        "contacts": valid_contacts,
        "outreach_emails": outreach_emails,
    }


_NON_NA_MARKERS = (
    "india",
    "bangalore",
    "bengaluru",
    "hyderabad",
    "pune",
    "chennai",
    "mumbai",
    "delhi",
    "noida",
    "gurgaon",
    "apac",
    "emea",
    "latam",
    "brazil",
    "london",
    "united kingdom",
    "germany",
    "berlin",
    "munich",
    "dublin",
    "poland",
    "singapore",
    "tokyo",
    "sydney",
)


def _is_north_america_target(location: str) -> bool:
    low = (location or "").strip().lower()
    if not low or low in ("n/a", "remote / specified", "anywhere", "all"):
        return True
    return not any(m in low for m in _NON_NA_MARKERS)


def _extract_role_and_location_hints(title: str, location: str) -> tuple[str, str, str]:
    """Derive targeted recruiter level, engineering domain, and location hints."""
    t_lower = (title or "").lower()
    is_early_career = any(k in t_lower for k in ("intern", "co-op", "coop", "student", "new grad", "early career"))
    recruiter_hint = (
        '"University Recruiter" OR "Campus Recruiter" OR "Early Career"'
        if is_early_career
        else '"Technical Recruiter" OR "Talent Acquisition"'
    )

    domain_keywords = [
        ("ai", "AI"),
        ("ml", "Machine Learning"),
        ("machine learning", "Machine Learning"),
        ("deep learning", "Deep Learning"),
        ("embedded", "Embedded"),
        ("firmware", "Firmware"),
        ("systems", "Systems"),
        ("database", "Database"),
        ("backend", "Backend"),
        ("security", "Security"),
        ("cloud", "Cloud"),
        ("data", "Data"),
        ("networking", "Networking"),
        ("robotics", "Robotics"),
        ("quantum", "Quantum"),
        ("platform", "Platform"),
        ("infrastructure", "Infrastructure"),
    ]
    matched_domains: list[str] = []
    for needle, label in domain_keywords:
        if re.search(rf"\b{re.escape(needle)}\b", t_lower) and label not in matched_domains:
            matched_domains.append(label)
        if len(matched_domains) >= 3:
            break
    domain_hint = " ".join(matched_domains) if matched_domains else "Software"

    clean_loc = (location or "").strip()
    if clean_loc.lower() in ("", "n/a", "remote / specified", "anywhere", "all"):
        loc_hint = "United States OR Canada"
    else:
        first_part = clean_loc.split(",")[0].strip()
        city_aliases = {
            "sf": "San Francisco",
            "nyc": "New York",
            "la": "Los Angeles",
            "dc": "Washington DC",
            "slc": "Salt Lake City",
        }
        loc_hint = city_aliases.get(first_part.lower(), first_part)
        if len(loc_hint) < 2:
            loc_hint = "United States OR Canada"

    return recruiter_hint, domain_hint, loc_hint


def _extract_conversation_id(stdout: str) -> str | None:
    """Extract conversation_id from agy `--output-format json` envelope."""
    try:
        outer = json.loads((stdout or "").strip())
        if isinstance(outer, dict):
            cid = outer.get("conversation_id")
            if isinstance(cid, str) and cid.strip():
                return cid.strip()
    except Exception:
        pass
    return None


def _run_agy_subprocess(
    agy_bin: str,
    prompt: str,
    conv_id: str | None = None,
) -> tuple[int, str, str]:
    """Execute agy CLI in isolated sandbox, optionally resuming a single shared session."""
    model = os.getenv("ANUBIS_OUTREACH_AGY_MODEL", "gemini-4-hydrogen-medium").strip()
    effort = os.getenv("ANUBIS_OUTREACH_AGY_EFFORT", "").strip()
    cmd = [
        agy_bin,
        "-p",
        prompt,
        "--model",
        model,
        "--disable-slash-commands",
        "--sandbox",
        "--dangerously-skip-permissions",
        "--output-format",
        "json",
        "--json-schema",
        str(SCHEMA_FILE),
        "--print-timeout",
        "45s",
    ]
    if effort and not model.endswith(("-low", "-medium", "-high", "-xhigh", "-max")):
        cmd.extend(["--effort", effort])
    if conv_id:
        cmd.extend(["--conversation", conv_id])

    proc = subprocess.Popen(
        cmd,
        cwd=str(SANDBOX_DIR),
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_clean_env(),
    )

    try:
        stdout, stderr = proc.communicate(timeout=50)
        return proc.returncode, stdout, stderr
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=2)
        except Exception:
            pass
        raise OutreachDiscoveryError(
            "Contact discovery timed out after 50s.",
            status_code=504,
            code="discovery_timeout",
        ) from exc


_THEORG_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)


def _fetch_theorg_next_data(url: str, timeout: float = 3.5) -> dict[str, Any]:
    """Fetch Next.js pageProps JSON from a TheOrg page, returning {} on failure."""
    req = urllib.request.Request(url, headers=_THEORG_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    match = _NEXT_DATA_RE.search(html)
    if not match:
        return {}
    payload = json.loads(match.group(1))
    return (payload.get("props") or {}).get("pageProps") or {}


def _resolve_theorg_slug(company: str) -> tuple[str | None, dict[str, Any]]:
    """Resolve TheOrg org slug and initial pageProps for a company."""
    clean = re.sub(
        r"\b(inc\.?|llc|corp\.?|corporation|ltd\.?|limited|co\.?)\b",
        "",
        (company or "").strip(),
        flags=re.IGNORECASE,
    )
    base_slug = re.sub(r"[^a-z0-9]+", "-", clean.lower()).strip("-")
    compact_slug = re.sub(r"[^a-z0-9]+", "", clean.lower())

    candidates: list[str] = []
    for s in (base_slug, compact_slug):
        if s and s not in candidates:
            candidates.append(s)

    for slug in candidates:
        try:
            props = _fetch_theorg_next_data(f"https://theorg.com/org/{slug}", timeout=3.5)
            if props.get("__APOLLO_STATE__"):
                return slug, props
        except Exception:
            continue

    try:
        from actions.web_search import _ddg_search  # optional local helper

        for hit in _ddg_search(f'site:theorg.com/org "{company}"', max_results=3):
            url = str(hit.get("url") or "")
            m = re.match(r"^https?://(?:www\.)?theorg\.com/org/([a-z0-9-]+)(?:/|$)", url, re.IGNORECASE)
            if not m:
                continue
            slug = m.group(1).lower()
            props = _fetch_theorg_next_data(f"https://theorg.com/org/{slug}", timeout=3.5)
            if props.get("__APOLLO_STATE__"):
                return slug, props
    except Exception:
        pass

    return None, {}


def _classify_theorg_role(role: str) -> str | None:
    """Classify a TheOrg role title into recruiter, hiring_manager, or engineer."""
    r = (role or "").lower()
    if any(k in r for k in ("recruit", "talent", "university", "campus", "early career", "people")):
        return "recruiter"
    if any(k in r for k in ("engineering manager", "development manager", "head of engineering", "vp of engineering", "vp engineering", "engineering director", "director of engineering", "cto", "chief technology", "engineering dev director")):
        return "hiring_manager"
    if any(k in r for k in ("software", "applied ai", "machine learning", "data scien", "platform", "infrastructure", "developer experience", "research scientist", "research engineer", "robotics", "systems engineer", "backend", "full stack", "frontend", "founding engineer")):
        return "engineer"
    if any(k in r for k in ("manager", "director", "staff", "principal")) and "engineer" in r:
        return "hiring_manager" if "manager" in r or "director" in r else "engineer"
    return None


def _fetch_theorg_contacts(
    company: str,
    target_title: str = "",
    target_location: str = "",
) -> list[dict[str, Any]]:
    """Fetch role-relevant, location-verified contacts directly from TheOrg org chart."""
    slug, page_props = _resolve_theorg_slug(company)
    if not slug or not page_props:
        return []

    apollo = page_props.get("__APOLLO_STATE__") or {}
    pre_filtered: list[tuple[int, dict[str, Any], str]] = []
    for key, pos in apollo.items():
        if not (key.startswith("LightPosition:") or key.startswith("FlatPosition:")):
            continue
        if not isinstance(pos, dict):
            continue
        name = str(pos.get("fullName") or "").strip()
        role = str(pos.get("role") or "").strip()
        person_slug = str(pos.get("slug") or "").strip()
        if not person_slug or not _is_valid_person_name(name) or _is_unrelated_role(role, target_title):
            continue
        category = _classify_theorg_role(role)
        if not category:
            continue
        pre_score = _score_candidate(
            {"name": name, "role_title": role, "category": category, "location": ""},
            target_title=target_title,
            target_location=target_location,
        )
        pre_filtered.append((pre_score, pos, category))

    if not pre_filtered:
        return []

    pre_filtered.sort(key=lambda pair: pair[0], reverse=True)
    top_candidates = pre_filtered[:8]
    enforce_na = _is_north_america_target(target_location)

    def _hydrate(entry: tuple[int, dict[str, Any], str]) -> dict[str, Any] | None:
        _, pos, category = entry
        person_slug = pos["slug"]
        try:
            pdata = _fetch_theorg_next_data(
                f"https://theorg.com/org/{slug}/org-chart/{person_slug}",
                timeout=3.5,
            )
        except Exception:
            return None

        init_pos = pdata.get("initialPosition") or {}
        loc_obj = init_pos.get("locationV2") or {}
        country_iso = str(loc_obj.get("countryIso") or "").upper()
        loc_str = str(loc_obj.get("locationString") or "").strip()
        if not loc_str:
            city = str(loc_obj.get("city") or "").strip()
            state = str(loc_obj.get("state") or "").strip()
            country = str(loc_obj.get("country") or "").strip()
            loc_str = ", ".join(p for p in (city, state, country) if p)

        if not loc_str:
            return None
        if enforce_na and country_iso not in ("US", "CA"):
            return None
        if not enforce_na and target_location.strip():
            loc_tokens = [t.strip().lower() for t in target_location.split(",") if t.strip()]
            if loc_tokens and not any(tok in loc_str.lower() for tok in loc_tokens):
                return None

        teams = [t.get("name") for t in (init_pos.get("teams") or []) if isinstance(t, dict) and t.get("name")]
        team_note = f"{teams[0]} — " if teams else ""
        return {
            "name": str(pos.get("fullName") or "").strip(),
            "role_title": str(pos.get("role") or "").strip(),
            "category": category,
            "location": loc_str,
            "linkedin_url": "",
            "match_hook": f"{team_note}{pos.get('role')} ({loc_str})",
        }

    verified: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for res in pool.map(_hydrate, top_candidates):
            if res:
                verified.append(res)
    return verified


def discover_contacts_for_job(
    company: str,
    title: str,
    location: str = "",
    apply_url: str = "",
) -> dict[str, Any]:
    """
    Discover 3-4 LinkedIn contacts and 1-2 corporate emails for an applied job
    via `agy` CLI in an isolated empty sandbox directory, reusing one shared
    conversation ID so lookups do not clutter `/resume`.
    """
    clean_company = (company or "").strip()
    clean_title = (title or "").strip()
    if not clean_company:
        raise OutreachDiscoveryError("Missing company name.", status_code=400, code="missing_company")

    agy_bin = find_agy_binary()
    if not agy_bin:
        raise OutreachDiscoveryError(
            "agy CLI binary not found on this host.",
            status_code=503,
            code="agy_not_installed",
        )

    if not _AGY_SEMAPHORE.acquire(blocking=False):
        raise OutreachDiscoveryError(
            "Contact discovery is busy (max 2 concurrent lookups). Try again in a moment.",
            status_code=429,
            code="busy",
        )

    try:
        _ensure_sandbox_and_schema()
        recruiter_hint, domain_hint, loc_hint = _extract_role_and_location_hints(clean_title, location)
        loc_clause = f' in or near "{loc_hint}"'
        region_rule = (
            "STRICTLY EXCLUDE anyone based outside North America (e.g., India, Bangalore, Hyderabad, EMEA, UK, APAC, LATAM)"
            if _is_north_america_target(location)
            else f'ONLY include contacts based in or near "{loc_hint}" and exclude unrelated regions'
        )

        prompt = (
            f'Find up to 4 real, named people at "{clean_company}"{loc_clause} relevant to '
            f'"{clean_title or "Software Engineer"}" (prefer {recruiter_hint}, {domain_hint} Engineering Managers, '
            f"or Staff/Senior {domain_hint} Engineers; {region_rule}). "
            "Run at most 3 search_web calls: "
            f'(1) query="{clean_company} ({recruiter_hint} OR Talent OR People OR Engineering OR {domain_hint}) -open-roles -jobs" with domain="theorg.com"; '
            f'(2) query="{clean_company} ({recruiter_hint} OR Engineering Manager OR Staff Engineer OR {domain_hint} Engineer) {loc_hint} team -jobs -hiring -salary -ashbyhq -greenhouse -lever"; '
            f'(3) query="{clean_company} careers recruiting email". '
            "STRICT RULES: "
            "(a) Do NOT use shell or file tools. "
            "(b) ONLY include real people with a full first and last name verbatim in search results—NEVER use placeholders like 'Talent Team' or 'Engineering Manager', and NEVER use initial-only last names like 'David A.'. "
            "(c) STRICTLY EXCLUDE Sales, Account Executives, GTM, CRO, CFO, Finance, Customer Success, Technical Support, Marketing, Legal, Board Directors, and current Interns. "
            "(d) Populate each contact's `location` with their verified city/state/country (or 'Unknown' if unverified); exclude unverified or out-of-region people. "
            "(e) Do NOT pad—if fewer than 3 verified, role-relevant people are found, return only the verified ones."
        )

        saved_conv_id = CONV_ID_FILE.read_text(encoding="utf-8").strip() if CONV_ID_FILE.exists() else None
        returncode, stdout, stderr = _run_agy_subprocess(agy_bin, prompt, conv_id=saved_conv_id)

        # Self-heal if saved conversation expired or hit context limits
        if returncode != 0 and saved_conv_id:
            try:
                CONV_ID_FILE.unlink(missing_ok=True)
            except Exception:
                pass
            returncode, stdout, stderr = _run_agy_subprocess(agy_bin, prompt, conv_id=None)

        if returncode != 0:
            err_snippet = (stderr or stdout or "").strip()[:200]
            status = 429 if "429" in err_snippet or "quota" in err_snippet.lower() else 502
            raise OutreachDiscoveryError(
                f"agy exited with code {returncode}: {err_snippet}",
                status_code=status,
                code="agy_execution_failed",
            )

        new_conv_id = _extract_conversation_id(stdout)
        if new_conv_id:
            try:
                CONV_ID_FILE.write_text(new_conv_id, encoding="utf-8")
            except Exception:
                pass

        raw_payload = unwrap_agy_json(stdout)
        theorg_contacts = _fetch_theorg_contacts(clean_company, clean_title, location)
        merged_contacts = list(theorg_contacts) + list(raw_payload.get("contacts") or [])
        raw_payload["contacts"] = merged_contacts
        raw_payload["_target_title"] = clean_title
        return _post_process_payload(
            raw_payload,
            company=clean_company,
            location=location,
            apply_url=apply_url,
        )
    finally:
        _AGY_SEMAPHORE.release()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Smoke-test agy contact discovery.")
    parser.add_argument("--company", required=True)
    parser.add_argument("--title", default="Software Engineer Intern")
    parser.add_argument("--location", default="")
    parser.add_argument("--url", default="")
    args = parser.parse_args()
    print(json.dumps(discover_contacts_for_job(args.company, args.title, args.location, args.url), indent=2))
