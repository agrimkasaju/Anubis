"""
Applied-Job Contact & Email Discovery via local `agy` CLI.

Runs `agy` in an isolated empty sandbox directory with `--effort low` and
`--disable-slash-commands` to minimize token consumption while using native
`search_web` to discover up to 4 real contacts and 1-2 corporate emails.
"""

from __future__ import annotations

import argparse
import concurrent.futures
from dataclasses import dataclass
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

OUTREACH_SCHEMA_VERSION = 2
SANDBOX_DIR = Path("/tmp/anubis_outreach_sandbox")
SCHEMA_FILE = Path("/tmp/anubis_contact_schema.json")
CONV_ID_FILE = Path.home() / ".anubis_outreach_conversation_id"

_AGY_SEMAPHORE = threading.BoundedSemaphore(2)
_CONV_SERIAL_LOCK = threading.Lock()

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
                    "team": {"type": "string"},
                    "location": {"type": "string"},
                    "linkedin_url": {"type": "string"},
                    "source_url": {"type": "string"},
                    "match_hook": {"type": "string"},
                },
                "required": ["name", "role_title"],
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
    r"\bfield engineer\b", r"\bfield applications\b", r"\bsolutions? engineering\b", r"\bsales engineering\b",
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
    "infrastructure", "security", "robotics", "hardware",
    "university", "campus", "early career",
)

_LEADERSHIP_HR_PATTERNS = (
    r"\bchief people officer\b",
    r"\bcpo\b",
    r"\bvp(?:,|\s+of)?\s+people\b",
    r"\bvice president(?:,|\s+of)?\s+people\b",
    r"\bhead of people\b",
    r"\bdirector of people\b",
)
_RECRUITER_PATTERNS = (
    r"\brecruiter\b",
    r"\brecruiting\b",
    r"\btalent acquisition\b",
    r"\btalent partner\b",
    r"\btalent lead\b",
    r"\bsourcer\b",
    r"\buniversity relations\b",
    r"\bcampus relations\b",
    r"\bearly career\b",
)
_LEADERSHIP_EXEC_PATTERNS = (
    r"\bceo\b",
    r"\bchief executive officer\b",
    r"\bpresident\b",
    r"\bcto\b",
    r"\bcso\b",
    r"\bcio\b",
    r"\bchief\s+(?:[a-z]+\s+){1,2}officer\b",
    r"\bchief scientist\b",
    r"\bchief technology\b",
    r"\bfounder\b",
    r"\bco-?founder\b",
    r"\bsvp\b",
    r"\bsenior vice president\b",
    r"\bevp\b",
    r"\bvice president\b",
    r"\bvp\b",
)
_HIRING_MANAGER_PATTERNS = (
    r"\bengineering manager\b",
    r"\bsoftware development manager\b",
    r"\bengineering development manager\b",
    r"\bdevelopment manager\b",
    r"\bdev manager\b",
    r"\btech lead manager\b",
    r"\bengineering team lead\b",
    r"\btlm\b",
    r"\bhead of engineering\b",
    r"\bdirector of engineering\b",
    r"\bengineering director\b",
    r"\bengineering dev director\b",
)
_TEAM_ENGINEER_PATTERNS = (
    r"\bmember of technical staff\b",
    r"\bmts\b",
    r"\bsoftware (?:development )?engineer\b",
    r"\bswe\b",
    r"\bsde\b",
    r"\b(?:applied )?(?:ai|ml|machine learning|deep learning|research) (?:engineer|scientist)\b",
    r"\b(?:systems|platform|infrastructure|backend|front.?end|full.?stack|data|robotics|embedded|firmware|hardware|security|cloud|optics|battery|compiler|founding) engineer\b",
    r"\b(?:staff|principal|senior|sr\.?|lead|distinguished|fellow)\s+(?:[a-z]+\s+){0,4}(?:engineer|scientist|developer|architect)\b",
    r"\b(?:design|validation|verification|product|test|process|memory|silicon|gpu|cpu|kernel|mlops|devops|site reliability|sre)\s+(?:[a-z]+\s+){0,2}(?:engineer|scientist|developer|architect)\b",
    r"\bsoftware developer\b",
    r"\bresearch engineer\b",
    r"\bresearch scientist\b",
)

_STOP_TEAM_TERMS = {
    "software", "engineer", "engineering", "developer", "development", "intern",
    "internship", "co-op", "coop", "student", "new", "grad", "summer", "fall",
    "winter", "spring", "remote", "hybrid", "onsite", "on-site", "full", "time",
    "associate", "junior", "senior", "staff", "general", "technical",
}

_PERSONA_PRIORITY = {
    "engineer": 3,
    "hiring_manager": 2,
    "recruiter": 1,
    "leadership": 0,
}

_BADGE_LABELS = {
    "recruiter": "Recruiter (HR)",
    "hiring_manager": "Hiring Manager",
    "engineer": "Team Engineer",
    "leadership": "Leadership",
}


@dataclass(frozen=True)
class RoleQuery:
    """Normalized role metadata stripped of intern/season noise for search and ranking."""

    core_role: str
    team_terms: tuple[str, ...]
    domain_terms: tuple[str, ...]
    level: str


def normalize_search_role(
    title: str,
    team_keywords: list[str] | tuple[str, ...] | None = None,
) -> RoleQuery:
    """Strip intern/co-op/season/year noise while preserving core role and team focus."""
    raw = (title or "").strip()
    t_low = raw.lower()
    is_early_career = any(
        re.search(rf"\b{pat}\b", t_low)
        for pat in (r"intern", r"internship", r"co-?op", r"student", r"new\s+grad", r"early\s+career")
    )
    level = "early_career" if is_early_career else "experienced"

    cleaned = re.sub(r"\[[^\]]*\]", " ", raw)
    cleaned = re.sub(
        r"\((?:[^)]*(?:summer|fall|winter|spring|20\d\d|co-?op|intern|remote|hybrid|canada|usa?|toronto|seattle|sf)[^)]*)\)",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\b(?:interns?|internships?|co-?ops?|students?|new\s+grads?|early\s+career|summer|fall|winter|spring|20\d\d)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–|,:;/")

    segments = [seg.strip(" -–|,:;/") for seg in re.split(r"\s+[-–|:]\s+", cleaned) if seg.strip(" -–|,:;/")]
    core_role = segments[0] if segments else "Software Engineer"
    core_role = re.sub(r"\s+", " ", core_role).strip() or "Software Engineer"

    team_terms: list[str] = []
    seen_terms: set[str] = set()

    def _add_term(term: str) -> None:
        t = re.sub(r"\s+", " ", (term or "").strip(" -–|,:;/()"))
        if len(t) < 2:
            return
        words = [w.lower() for w in re.findall(r"[A-Za-z0-9+#-]+", t)]
        if not words or all(w in _STOP_TEAM_TERMS for w in words):
            return
        low = t.lower()
        if low not in seen_terms:
            seen_terms.add(low)
            team_terms.append(t)

    for seg in segments[1:]:
        for sub in re.split(r"[,/&]", seg):
            _add_term(sub)
        if "artificial general intelligence" in seg.lower():
            _add_term("AGI")

    for kw in (team_keywords or []):
        _add_term(str(kw))
        if len(team_terms) >= 6:
            break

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
    search_blob = f"{t_low} {' '.join(t.lower() for t in team_terms)}"
    for needle, label in domain_keywords:
        if re.search(rf"\b{re.escape(needle)}\b", search_blob) and label not in matched_domains:
            matched_domains.append(label)
        if len(matched_domains) >= 3:
            break

    return RoleQuery(
        core_role=core_role,
        team_terms=tuple(team_terms[:6]),
        domain_terms=tuple(matched_domains) if matched_domains else ("Software",),
        level=level,
    )


def _is_unrelated_role(role_title: str, target_title: str = "") -> bool:
    """Return True when candidate's role is unrelated to hiring or executing the target job."""
    role_low = (role_title or "").strip().lower()
    if not role_low:
        return True
    if any(re.search(pat, role_low) for pat in _ALWAYS_EXCLUDED_PATTERNS):
        return True

    target_low = (target_title or "").lower()
    if "field" not in target_low and not any(
        w in target_low
        for w in ("sales", "gtm", "account", "revenue", "business development", "partnerships", "customer success", "marketing", "solutions")
    ):
        if any(re.search(pat, role_low) for pat in _SALES_GTM_PATTERNS):
            return True

    if not any(w in target_low for w in ("finance", "accounting", "legal", "counsel", "audit", "tax")):
        if any(re.search(pat, role_low) for pat in _FINANCE_LEGAL_PATTERNS):
            return True

    if not any(w in target_low for w in ("support", "helpdesk")):
        if any(re.search(pat, role_low) for pat in _SUPPORT_PATTERNS):
            return True

    if re.search(r"\bdirector\b", role_low) and not any(
        re.search(rf"\b{re.escape(w)}\b", role_low) for w in _RELEVANT_DIRECTOR_WORDS
    ):
        return True

    return False


def classify_persona(
    role_title: str,
    target_title: str = "",
    is_startup: bool = False,
) -> tuple[str, str] | None:
    """Deterministically map a role title to `(category, badge_label)` or None if excluded."""
    if _is_unrelated_role(role_title, target_title):
        return None
    r = (role_title or "").strip().lower()

    has_recruiting_scope = any(re.search(pat, r) for pat in _RECRUITER_PATTERNS)
    if any(re.search(pat, r) for pat in _LEADERSHIP_HR_PATTERNS) and not has_recruiting_scope:
        return ("leadership", "HR Leadership")

    if has_recruiting_scope or (
        re.search(r"\btalent\b", r)
        and any(re.search(rf"\b{w}\b", r) for w in ("people", "hr", "university", "campus", "hiring", "tech", "engineering"))
    ):
        return ("recruiter", "Recruiter (HR)")

    if any(re.search(pat, r) for pat in _LEADERSHIP_EXEC_PATTERNS):
        is_founder = bool(re.search(r"\b(?:co-?founder|founder)\b", r))
        if is_founder and is_startup:
            return ("leadership", "Founder")
        return ("leadership", "Leadership")

    if any(re.search(pat, r) for pat in _HIRING_MANAGER_PATTERNS):
        return ("hiring_manager", "Hiring Manager")

    if re.search(r"\b(?:manager|head of|director)\b", r) and re.search(
        r"\b(?:engineering|software|ai|ml|data|research|platform|infrastructure|robotics|security|hardware|systems)\b",
        r,
    ) and not re.search(r"\b(?:people|hr|recruiting|talent|product manager|program manager|project manager)\b", r):
        return ("hiring_manager", "Hiring Manager")

    if any(re.search(pat, r) for pat in _TEAM_ENGINEER_PATTERNS):
        return ("engineer", "Team Engineer")

    # Hybrid title fallback: e.g. 'Team Lead, Infrastructure'
    if re.search(r"\btech lead\b", r) and not re.search(r"\b(?:sales|marketing|finance)\b", r):
        return ("engineer", "Team Engineer")

    return None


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
    "toronto": (
        "toronto", "north york", "markham", "mississauga", "scarborough",
        "etobicoke", "oakville", "waterloo", "kitchener", "ontario",
    ),
    "ottawa": ("ottawa", "kanata", "nepean", "gatineau"),
    "vancouver": ("vancouver", "burnaby", "richmond", "surrey"),
    "montreal": ("montreal", "montréal", "laval", "quebec"),
    "calgary": ("calgary", "edmonton"),
}

_US_STATE_NAMES = (
    "california", "washington", "new york", "texas", "massachusetts", "illinois",
    "colorado", "georgia", "virginia", "north carolina", "oregon", "arizona",
    "pennsylvania", "florida", "michigan", "utah", "new jersey", "maryland",
    "idaho", "united states", "usa",
)
_CANADA_MARKERS = (
    "canada", "toronto", "vancouver", "ottawa", "kanata", "montreal",
    "waterloo", "kitchener", "markham", "mississauga", "calgary", "ontario",
)
_UNVERIFIED_LOC_VALUES = {"unknown", "unverified", "n/a", "none", "global", "anywhere"}
_PLACEHOLDER_LOCATIONS = {"", "n/a", "remote / specified", "anywhere", "all", "unknown", "none"}
_WORKDAY_JOB_LOC_RE = re.compile(r"myworkdayjobs\.com/[^/]+/job/([^/?#]+)/", re.IGNORECASE)
_SITE_BUILDING_WORDS = {"main", "site", "campus", "hq", "building", "bldg", "office", "ridder"}
_COUNTRY_NAMES = {"canada", "usa", "us", "united states"}
_REGION_CODES = {
    "on", "bc", "qc", "ab", "mb", "sk", "ns", "nb",
    "ca", "wa", "ny", "tx", "ma", "il", "co", "ga", "va", "nc", "or", "az",
    "pa", "fl", "mi", "ut", "nj", "md", "id", "mn", "oh", "wi", "nv",
}


def _parse_workday_loc_slug(slug: str) -> str:
    """Convert a Workday URL `/job/<loc-slug>/` segment into `'City, State, Country'`."""
    raw = (slug or "").strip("/")
    if not raw:
        return ""

    if "---" in raw:
        segments = [s.strip("-") for s in raw.split("---") if s.strip("-")]
        cleaned_groups: list[str] = []
        for idx, seg in enumerate(segments):
            words = [w for w in seg.split("-") if w]
            # Drop dedicated site-only segment like `Main-Site` unless it's the only segment
            if idx > 0 and all(w.lower() in _SITE_BUILDING_WORDS for w in words):
                continue
            while len(words) > 1 and words[-1].lower() in _SITE_BUILDING_WORDS:
                words.pop()
            if not words:
                continue
            if len(words) >= 2 and words[-1].lower() in _REGION_CODES and len(cleaned_groups) == 0:
                cleaned_groups.append(" ".join(words[:-1]))
                cleaned_groups.append(words[-1].upper())
            elif len(words) == 1 and words[0].lower() in _REGION_CODES:
                cleaned_groups.append(words[0].upper())
            elif len(words) == 1 and words[0].lower() in {"us", "usa"}:
                cleaned_groups.append(words[0].upper())
            else:
                cleaned_groups.append(" ".join(words))

        if not cleaned_groups:
            return ""
        if len(cleaned_groups) >= 2 and cleaned_groups[0].lower() in _COUNTRY_NAMES:
            country = cleaned_groups[0]
            rest = cleaned_groups[1:]
            if len(rest) >= 2 and len(rest[0]) == 2 and rest[0].lower() in _REGION_CODES:
                return ", ".join([*rest[1:], rest[0], country])
            return ", ".join([*rest, country])
        return ", ".join(cleaned_groups)

    words = [w for w in raw.split("-") if w]
    while len(words) > 1 and words[-1].lower() in _SITE_BUILDING_WORDS:
        words.pop()
    if not words:
        return ""

    country = ""
    if words[0].lower() in _COUNTRY_NAMES:
        raw_country = words.pop(0)
        country = raw_country.upper() if raw_country.lower() in {"us", "usa"} else raw_country

    region = ""
    if words and len(words) >= 2 and words[0].lower() in _REGION_CODES:
        region = words.pop(0).upper()
    elif words and len(words) >= 2 and words[-1].lower() in _REGION_CODES:
        region = words.pop().upper()

    city = " ".join(words).strip()
    parts = [p for p in (city, region, country) if p]
    return ", ".join(parts)


def resolve_effective_location(
    location: str = "",
    apply_url: str = "",
    description_excerpt: str = "",
) -> str:
    """Resolve concrete city/region location from explicit location, Workday apply_url, or description excerpt."""
    clean_loc = (location or "").strip()
    if clean_loc.lower() not in _PLACEHOLDER_LOCATIONS:
        return clean_loc

    if apply_url:
        m = _WORKDAY_JOB_LOC_RE.search(apply_url)
        if m:
            parsed = _parse_workday_loc_slug(m.group(1))
            if parsed and parsed.lower() not in _PLACEHOLDER_LOCATIONS:
                return parsed

    if description_excerpt:
        m_desc = re.search(
            r"\bLocation\s*:\s*([A-Za-z][A-Za-z0-9 ,./-]{2,60}?)(?:\s+(?:We\b|Our\b|About\b|Role\b|Overview\b|Job\b|Responsibilities\b|Qualifications\b|The\b)|\n|$)",
            description_excerpt,
        )
        if m_desc:
            raw_tokens = [tok.strip(" .") for tok in m_desc.group(1).split(",") if tok.strip(" .")]
            deduped: list[str] = []
            seen_tok: set[str] = set()
            for tok in raw_tokens:
                low = tok.lower()
                if low not in seen_tok:
                    seen_tok.add(low)
                    deduped.append(tok)
            if deduped:
                if len(deduped) >= 2 and deduped[0].lower() in _COUNTRY_NAMES:
                    country = deduped[0]
                    rest = deduped[1:]
                    if len(rest) >= 2 and rest[0].lower() in _REGION_CODES:
                        ordered = [*rest[1:], rest[0], country]
                    else:
                        ordered = [*rest, country]
                    return ", ".join(ordered)
                candidate = ", ".join(deduped)
                if candidate.lower() not in _PLACEHOLDER_LOCATIONS:
                    return candidate

    return clean_loc if clean_loc.lower() not in _PLACEHOLDER_LOCATIONS else ""


def _is_canada_target(target_location: str) -> bool:
    low = (target_location or "").lower()
    return any(re.search(rf"\b{re.escape(m)}\b", low) for m in _CANADA_MARKERS) or bool(
        re.search(r",\s*(?:on|bc|qc|ab)\b", low)
    )


def _expand_target_metro(target_location: str) -> tuple[str, tuple[str, ...]]:
    """Return canonical city hint and metro keyword tuple for a target location."""
    raw = (target_location or "").strip().lower()
    first = raw.split(",")[0].strip()
    alias_map = {
        "sf": "san francisco",
        "bay area": "san francisco",
        "nyc": "new york",
        "la": "los angeles",
        "gta": "toronto",
    }
    canon = alias_map.get(first, first)
    for hub, members in _METRO_CLUSTERS.items():
        if canon == hub or canon in members:
            return hub, members
    return canon, (canon,) if canon else ()


def _location_score(contact_loc: str, role_title: str, hook: str, target_location: str) -> int:
    """Score geographic alignment: target metro > same country/state > cross-border."""
    combined = f"{contact_loc} {role_title} {hook}".lower()
    target_city, metro_terms = _expand_target_metro(target_location)
    if metro_terms and any(term and re.search(rf"\b{re.escape(term)}\b", combined) for term in metro_terms):
        return 100

    canada_target = _is_canada_target(target_location)
    is_canada_contact = any(re.search(rf"\b{re.escape(m)}\b", combined) for m in _CANADA_MARKERS) or bool(
        re.search(r",\s*(?:on|bc|qc|ab)\b", combined)
    )
    if canada_target:
        if is_canada_contact:
            return 65
        if any(re.search(rf"\b{re.escape(m)}\b", combined) for m in _US_STATE_NAMES) or re.search(
            r",\s*[a-z]{2}\b", contact_loc.lower()
        ):
            return 15
        return 0

    if is_canada_contact:
        return 15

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
    team_terms: tuple[str, ...] = (),
    is_startup: bool = False,
) -> int:
    """Compute relatability-first ranking score combining location, persona, and team match."""
    role = str(item.get("role_title") or "").lower()
    hook = str(item.get("match_hook") or "").lower()
    team_field = str(item.get("team") or "").lower()
    loc = str(item.get("location") or "").lower()
    cat = str(item.get("category") or "engineer").lower()

    score = _location_score(loc, role, hook, target_location)

    if cat == "engineer":
        if any(re.search(rf"\b{w}\b", role) for w in ("principal", "distinguished", "fellow")):
            score += 50 if is_startup else 45
        else:
            score += 60
    elif cat == "hiring_manager":
        score += 40
    elif cat == "recruiter":
        score += 30 if is_startup else 38
        if any(k in role for k in ("university", "campus", "early career", "emerging talent")):
            score += 5
    else:
        is_founder = bool(re.search(r"\b(?:co-?founder|founder)\b", role))
        if is_startup and is_founder:
            score += 35
        else:
            score += 5
            if not is_startup and re.search(
                r"\b(?:ceo|chief executive|cfo|coo|cro|cpo|cto|svp|senior vice president|president|chief people|chief technology)\b",
                role,
            ):
                score -= 30

    match_blob = f"{role} {team_field} {hook}"
    if team_terms and any(re.search(rf"\b{re.escape(t.lower())}\b", match_blob) for t in team_terms):
        score += 25

    if any(k in match_blob for k in ("carleton", "canada", "new grad", "former intern", "ex-intern", "early career")):
        score += 10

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


def _infer_is_startup(raw_data: dict[str, Any], candidates: list[dict[str, Any]]) -> bool:
    explicit = raw_data.get("_is_startup")
    if explicit is not None:
        return bool(explicit)
    theorg_size = int(raw_data.get("_theorg_size") or 0)
    if theorg_size >= 50:
        return False
    if 1 <= theorg_size < 50:
        return True
    roles_blob = " | ".join(str(c.get("role_title") or "").lower() for c in candidates)
    has_big_co_markers = bool(
        re.search(r"\b(?:svp|senior vice president|president|chief people|university recruiter|campus recruiter)\b", roles_blob)
    )
    has_founder = bool(re.search(r"\b(?:co-?founder|founder)\b", roles_blob))
    return has_founder and not has_big_co_markers


def _build_best_target_reason(contact: dict[str, Any], team_terms: tuple[str, ...]) -> str:
    cat = contact.get("category", "engineer")
    role = (contact.get("role_title") or "").strip()
    loc = (contact.get("location") or "").split(",")[0].strip()
    matched_team = next(
        (t for t in team_terms if re.search(rf"\b{re.escape(t.lower())}\b", f"{role} {contact.get('match_hook') or ''}".lower())),
        None,
    )
    if cat == "engineer":
        prefix = f"Relatable engineer on {matched_team}" if matched_team else f"Relatable {role or 'engineer'}"
    elif cat == "hiring_manager":
        prefix = "Hiring manager (no team engineer indexed)"
    elif cat == "recruiter":
        prefix = "Recruiter (no engineer or manager indexed)"
    else:
        label = contact.get("persona_label") or "Leadership"
        prefix = f"{label} (fallback contact)"
    return f"{prefix} — {loc}" if loc and loc.lower() not in _UNVERIFIED_LOC_VALUES else prefix


def _select_contact_slots(
    scored_items: list[tuple[tuple[int, int, int, int, str], dict[str, Any]]],
    is_startup: bool,
    team_terms: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Select up to 4 contacts prioritizing 1-2 team engineers, 1 hiring_manager, 1 recruiter."""
    ordered = [dict(item) for _, item in sorted(scored_items, key=lambda pair: pair[0], reverse=True)]
    if not ordered:
        return []

    chosen_idx: list[int] = []
    used: set[int] = set()

    def _pick_first(cat: str, max_add: int = 1) -> int:
        added = 0
        for i, item in enumerate(ordered):
            if i in used or item.get("category") != cat:
                continue
            chosen_idx.append(i)
            used.add(i)
            added += 1
            if added >= max_add:
                break
        return added

    # Target mix: up to 2 relatable engineers first, plus 1 hiring manager and 1 HR recruiter
    _pick_first("engineer", max_add=2)
    _pick_first("hiring_manager", max_add=1)
    _pick_first("recruiter", max_add=1)

    leadership_used = sum(1 for i in chosen_idx if ordered[i].get("category") == "leadership")
    if len(chosen_idx) < 4:
        for i, item in enumerate(ordered):
            if len(chosen_idx) >= 4:
                break
            if i in used:
                continue
            if item.get("category") == "leadership":
                if not is_startup and (leadership_used >= 1 or len(chosen_idx) >= 2):
                    continue
                if not is_startup and re.search(
                    r"\b(?:ceo|chief executive|cfo|coo|cro|cpo|cto|svp|senior vice president|president|chief people)\b",
                    str(item.get("role_title") or "").lower(),
                ) and chosen_idx:
                    continue
            chosen_idx.append(i)
            used.add(i)
            if item.get("category") == "leadership":
                leadership_used += 1

    # Display order: relatable engineers on top, then hiring manager, then recruiter, then fallback leadership
    display_rank = {"engineer": 0, "hiring_manager": 1, "recruiter": 2, "leadership": 3}
    selected = [ordered[i] for i in chosen_idx]
    selected_with_pos = list(enumerate(selected))
    selected_with_pos.sort(key=lambda pair: (display_rank.get(pair[1].get("category", "leadership"), 4), pair[0]))
    final_contacts = [item for _, item in selected_with_pos]

    for idx, c in enumerate(final_contacts):
        c["best_target"] = idx == 0
        if idx == 0:
            c["why"] = _build_best_target_reason(c, team_terms)
    return final_contacts


def _post_process_payload(
    raw_data: dict[str, Any],
    company: str = "",
    location: str = "",
    apply_url: str = "",
    skip_mx: bool = False,
) -> dict[str, Any]:
    """Validate names, roles, locations, LinkedIn URLs, classify & rank by relatability, and verify emails."""
    from urllib.parse import quote_plus

    target_title = str(raw_data.get("_target_title") or "")
    team_keywords = tuple(raw_data.get("_team_keywords") or ())
    role_query = normalize_search_role(target_title, team_keywords=team_keywords)
    is_startup = _infer_is_startup(raw_data, [c for c in (raw_data.get("contacts") or []) if isinstance(c, dict)])

    domain = _normalize_domain(str(raw_data.get("company_domain") or ""), apply_url=apply_url)
    enforce_na = _is_north_america_target(location)
    has_target_loc = bool((location or "").strip()) and (location or "").strip().lower() not in (
        "n/a", "remote / specified", "anywhere", "all",
    )

    candidates: list[tuple[tuple[int, int, int, int, str], dict[str, Any]]] = []
    seen_keys: set[str] = set()
    for idx, item in enumerate(raw_data.get("contacts") or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        role_title = str(item.get("role_title") or "").strip()
        if not _is_valid_person_name(name):
            continue

        persona = classify_persona(role_title, target_title=target_title, is_startup=is_startup)
        if not persona:
            continue
        cat, badge_label = persona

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
            has_in_url = 1
        else:
            dedupe_key = re.sub(r"\s+", " ", name.lower())
            loc_kw = location.split(",")[0].strip() if location else ""
            kw = quote_plus(f"{name} {company} {loc_kw}".strip())
            canon_url = f"https://www.linkedin.com/search/results/people/?keywords={kw}"
            has_in_url = 0

        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        cleaned: dict[str, Any] = {
            "name": name,
            "role_title": role_title,
            "category": cat,
            "persona_label": badge_label,
            "linkedin_url": canon_url,
            "match_hook": hook or None,
        }
        if item.get("team"):
            cleaned["team"] = str(item["team"]).strip()[:60]
        if contact_loc:
            cleaned["location"] = contact_loc
        if item.get("email"):
            cleaned["email"] = item["email"]
        if item.get("email_confidence"):
            cleaned["email_confidence"] = item["email_confidence"]

        score = _score_candidate(
            {**cleaned, "location": contact_loc, "team": item.get("team") or ""},
            target_title=target_title,
            target_location=location,
            team_terms=role_query.team_terms,
            is_startup=is_startup,
        )
        sort_key = (
            score,
            _PERSONA_PRIORITY.get(cat, 0),
            has_in_url + (1 if contact_loc else 0),
            -idx,
            name.lower(),
        )
        candidates.append((sort_key, cleaned))

    valid_contacts = _select_contact_slots(candidates, is_startup=is_startup, team_terms=role_query.team_terms)

    if skip_mx:
        outreach_emails = list(raw_data.get("_cached_emails") or [])[:2]
    else:
        outreach_emails = _build_emails(
            company_domain=domain,
            raw_public_emails=[str(e) for e in (raw_data.get("public_emails") or [])],
            contacts=valid_contacts,
        )

    return {
        "company_domain": domain,
        "contacts": valid_contacts,
        "outreach_emails": outreach_emails,
        "outreach_schema_version": OUTREACH_SCHEMA_VERSION,
    }


def reprocess_cached_contacts(entry: dict[str, Any]) -> dict[str, Any]:
    """Re-classify and re-rank cached schema-v1 contacts locally with zero network calls."""
    raw = {
        "_target_title": entry.get("title") or "",
        "_team_keywords": entry.get("team_keywords") or [],
        "company_domain": entry.get("company_domain") or "",
        "public_emails": [],
        "_cached_emails": entry.get("outreach_emails") or [],
        "contacts": entry.get("contacts") or [],
    }
    return _post_process_payload(
        raw,
        company=entry.get("company") or "",
        location=entry.get("location") or "",
        apply_url=entry.get("apply_url") or "",
        skip_mx=True,
    )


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


def _extract_role_and_location_hints(
    title: str,
    location: str,
    team_keywords: list[str] | tuple[str, ...] | None = None,
) -> tuple[str, str, str]:
    """Derive targeted recruiter level, engineering domain, and location hints."""
    nq = normalize_search_role(title, team_keywords=team_keywords)
    recruiter_hint = (
        '"University Recruiter" OR "Campus Recruiter" OR "Early Career"'
        if nq.level == "early_career"
        else '"Technical Recruiter" OR "Talent Acquisition"'
    )
    domain_hint = " ".join(nq.domain_terms) if nq.domain_terms else "Software"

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
            "gta": "Toronto",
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
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429):
                return None, {}
            continue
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


def _classify_theorg_role(
    role: str,
    target_title: str = "",
    is_startup: bool = False,
) -> str | None:
    """Classify a TheOrg role title via shared deterministic word-boundary persona rules."""
    res = classify_persona(role, target_title=target_title, is_startup=is_startup)
    return res[0] if res else None


def _parse_theorg_hit_title(title: str) -> tuple[str, str]:
    """Extract `(name, role)` from a search snippet like `'Jake Harwood - Senior Staff Software Architect at Nvidia | The Org'`."""
    clean = re.sub(r"\s*\|\s*The\s+Org.*$", "", (title or "").strip(), flags=re.IGNORECASE)
    if " - " not in clean:
        return "", ""
    name_part, rest = clean.split(" - ", 1)
    role_part = re.split(r"\s+(?:at|@)\s+", rest, maxsplit=1, flags=re.IGNORECASE)[0]
    return name_part.strip(), role_part.strip()


def _theorg_city_search_candidates(
    slug: str,
    target_location: str,
    domain_hint: str,
) -> list[dict[str, Any]]:
    """Find city-specific TheOrg profile slugs via DDG when `/org/{slug}` only embeds HQ executives."""
    canon_city, _ = _expand_target_metro(target_location)
    loc_word = target_location.split(",")[0].strip() if target_location else ""
    if not loc_word or loc_word.lower() in ("n/a", "remote / specified", "anywhere", "all"):
        return []
    search_city = canon_city.title() if canon_city and len(canon_city) > len(loc_word) else loc_word

    candidates: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    try:
        from actions.web_search import _ddg_search
    except Exception:
        return []

    queries = [f"site:theorg.com/org/{slug} {search_city}"]
    if domain_hint and domain_hint != "Software":
        first_domain = domain_hint.split()[0]
        queries.append(f'site:theorg.com/org/{slug} {search_city} ({first_domain} OR Engineer OR Recruiter OR Manager)')
    else:
        queries.append(f"site:theorg.com/org/{slug} {search_city} (Engineer OR Recruiter OR Manager)")

    pat = re.compile(
        rf"^https?://(?:www\.)?theorg\.com/org/{re.escape(slug)}/(?:org-chart|person)/([a-z0-9-]+)(?:/|\?|$)",
        re.IGNORECASE,
    )
    for q_idx, query in enumerate(queries):
        if q_idx == 1 and len(candidates) >= 4:
            break
        try:
            hits = _ddg_search(query, max_results=6)
        except Exception:
            continue
        for hit in hits:
            url = str(hit.get("url") or "")
            m = pat.match(url)
            if not m:
                continue
            person_slug = m.group(1).lower()
            if person_slug in seen_slugs:
                continue
            seen_slugs.add(person_slug)
            parsed_name, parsed_role = _parse_theorg_hit_title(str(hit.get("title") or ""))
            snippet_blob = f"{hit.get('title') or ''} {hit.get('snippet') or ''} {hit.get('body') or ''}".lower()
            candidates.append({
                "fullName": parsed_name,
                "role": parsed_role,
                "slug": person_slug,
                "theorg_path": url.split("theorg.com", 1)[-1].split("?", 1)[0],
                "_from_city_search": True,
                "_snippet_blob": snippet_blob,
            })
    return candidates


def _fetch_theorg_bundle(
    company: str,
    target_title: str = "",
    target_location: str = "",
    team_keywords: list[str] | tuple[str, ...] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Fetch role-relevant, location-verified contacts from TheOrg plus org position count."""
    slug, page_props = _resolve_theorg_slug(company)
    if not slug or not page_props:
        return [], 0

    apollo = page_props.get("__APOLLO_STATE__") or {}
    all_positions = [
        pos
        for key, pos in apollo.items()
        if (key.startswith("LightPosition:") or key.startswith("FlatPosition:")) and isinstance(pos, dict)
    ]
    org_size = len(all_positions)
    is_startup = 0 < org_size < 50
    nq = normalize_search_role(target_title, team_keywords=team_keywords)
    domain_hint = " ".join(nq.domain_terms) if nq.domain_terms else "Software"

    city_hits = _theorg_city_search_candidates(slug, target_location, domain_hint)
    pre_filtered: list[tuple[tuple[int, int, int], dict[str, Any], str | None]] = []
    seen_person_slugs: set[str] = set()

    for pos in city_hits:
        person_slug = str(pos.get("slug") or "").strip().lower()
        if not person_slug or person_slug in seen_person_slugs:
            continue
        role = str(pos.get("role") or "").strip()
        if role:
            category = _classify_theorg_role(role, target_title=target_title, is_startup=is_startup)
            if not category:
                continue
        else:
            category = None
        seen_person_slugs.add(person_slug)
        pre_filtered.append(((1, 100, _PERSONA_PRIORITY.get(category or "engineer", 2)), pos, category))

    for pos in all_positions:
        name = str(pos.get("fullName") or "").strip()
        role = str(pos.get("role") or "").strip()
        person_slug = str(pos.get("slug") or "").strip()
        if not person_slug or person_slug.lower() in seen_person_slugs or not _is_valid_person_name(name):
            continue
        category = _classify_theorg_role(role, target_title=target_title, is_startup=is_startup)
        if not category:
            continue
        seen_person_slugs.add(person_slug.lower())
        pre_score = _score_candidate(
            {"name": name, "role_title": role, "category": category, "location": ""},
            target_title=target_title,
            target_location=target_location,
            team_terms=nq.team_terms,
            is_startup=is_startup,
        )
        # Prioritize city hits first, then relatable engineers/managers/recruiters
        pre_filtered.append(((0, pre_score, _PERSONA_PRIORITY.get(category, 0)), pos, category))

    if not pre_filtered:
        return [], org_size

    pre_filtered.sort(key=lambda pair: pair[0], reverse=True)
    max_hydrate = 16 if (city_hits or _is_canada_target(target_location)) else 12
    top_candidates = pre_filtered[:max_hydrate]
    enforce_na = _is_north_america_target(target_location)
    canada_target = _is_canada_target(target_location)

    def _hydrate(entry: tuple[tuple[int, int, int], dict[str, Any], str | None]) -> tuple[str, dict[str, Any]] | None:
        _, pos, preset_cat = entry
        person_slug = pos["slug"]
        url_path = pos.get("theorg_path") or f"/org/{slug}/org-chart/{person_slug}"
        pdata: dict[str, Any] = {}
        try:
            pdata = _fetch_theorg_next_data(f"https://theorg.com{url_path}", timeout=3.5)
        except Exception:
            # Retry alternate `/person/` vs `/org-chart/` route once if needed
            alt_path = url_path.replace("/person/", "/org-chart/") if "/person/" in url_path else f"/org/{slug}/person/{person_slug}"
            try:
                pdata = _fetch_theorg_next_data(f"https://theorg.com{alt_path}", timeout=3.5)
            except Exception:
                return None

        init_pos = pdata.get("initialPosition") or {}
        name = str(init_pos.get("fullName") or pos.get("fullName") or "").strip()
        role = str(init_pos.get("currentRole") or pos.get("role") or "").strip()
        if not _is_valid_person_name(name) or not role:
            return None

        category = _classify_theorg_role(role, target_title=target_title, is_startup=is_startup) or preset_cat
        if not category:
            return None

        loc_obj = init_pos.get("locationV2") or {}
        country_iso = str(loc_obj.get("countryIso") or "").upper()
        loc_str = str(loc_obj.get("locationString") or "").strip()
        if not loc_str:
            city = str(loc_obj.get("city") or "").strip()
            state = str(loc_obj.get("state") or "").strip()
            country = str(loc_obj.get("country") or "").strip()
            loc_str = ", ".join(p for p in (city, state, country) if p)

        if not loc_str:
            _, metro_terms = _expand_target_metro(target_location)
            snippet_blob = str(pos.get("_snippet_blob") or "")
            if pos.get("_from_city_search") and target_location.strip() and (
                not metro_terms or any(re.search(rf"\b{re.escape(m)}\b", snippet_blob) for m in metro_terms)
            ):
                loc_str = target_location.strip()
            else:
                return None
        if enforce_na and country_iso and country_iso not in ("US", "CA"):
            return None
        if not enforce_na and target_location.strip():
            loc_tokens = [t.strip().lower() for t in target_location.split(",") if t.strip()]
            if loc_tokens and not any(tok in loc_str.lower() for tok in loc_tokens):
                return None

        teams = [t.get("name") for t in (init_pos.get("teams") or []) if isinstance(t, dict) and t.get("name")]
        team_note = f"{teams[0]} — " if teams else ""
        return country_iso, {
            "name": name,
            "role_title": role,
            "category": category,
            "team": teams[0] if teams else "",
            "location": loc_str,
            "linkedin_url": "",
            "match_hook": f"{team_note}{role} ({loc_str})",
        }

    verified_all: list[tuple[str, dict[str, Any]]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for res in pool.map(_hydrate, top_candidates):
            if res:
                verified_all.append(res)

    if canada_target:
        ca_only = [
            item
            for iso, item in verified_all
            if iso == "CA" or _is_canada_target(item.get("location") or "")
        ]
        if ca_only:
            return ca_only, org_size

    return [item for _, item in verified_all], org_size


def _fetch_theorg_contacts(
    company: str,
    target_title: str = "",
    target_location: str = "",
) -> list[dict[str, Any]]:
    """Fetch role-relevant, location-verified contacts directly from TheOrg org chart."""
    contacts, _ = _fetch_theorg_bundle(company, target_title=target_title, target_location=target_location)
    return contacts


def discover_contacts_for_job(
    company: str,
    title: str,
    location: str = "",
    apply_url: str = "",
    team_keywords: list[str] | tuple[str, ...] | None = None,
    description_excerpt: str = "",
) -> dict[str, Any]:
    """
    Discover up to 4 LinkedIn contacts (relatable engineers first, plus hiring manager and HR backup)
    and 1-2 corporate emails via `agy` CLI in an isolated empty sandbox directory.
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
        effective_location = resolve_effective_location(
            location=location,
            apply_url=apply_url,
            description_excerpt=description_excerpt,
        )
        nq = normalize_search_role(clean_title, team_keywords=team_keywords)
        recruiter_hint, domain_hint, loc_hint = _extract_role_and_location_hints(
            clean_title,
            effective_location,
            team_keywords=team_keywords,
        )
        domain_first = nq.domain_terms[0] if nq.domain_terms else "Software"
        team_phrase = f'"{nq.team_terms[0]}"' if nq.team_terms else domain_first
        loc_clause = f' in or near "{loc_hint}"'
        region_rule = (
            "STRICTLY EXCLUDE anyone based outside North America (e.g., India, Bangalore, Hyderabad, EMEA, UK, APAC, LATAM)"
            if _is_north_america_target(effective_location)
            else f'ONLY include contacts based in or near "{loc_hint}" and exclude unrelated regions'
        )

        prompt = (
            f'Find up to 6 real, named people at "{clean_company}"{loc_clause} relevant to '
            f'"{nq.core_role}" (team/focus: {team_phrase}; {region_rule}). '
            "Prefer: (1) Staff/Senior/Software/ML/Research Engineers on this team, "
            "(2) Engineering Manager / Research Manager / SDM, and (3) University/Technical Recruiter. "
            "Run at most 3 search_web calls (keep queries simple without `-exclusions` or parentheses): "
            f'(1) query="{clean_company} {loc_hint} Engineer OR Manager site:theorg.com"; '
            f'(2) query="{clean_company} {loc_hint} {domain_first} Recruiter OR Manager"; '
            f'(3) query="{clean_company} careers recruiting email". '
            "Populate each contact's `team`, `source_url`, `location`, `linkedin_url`, and `match_hook`. "
            "STRICT RULES: "
            "(a) Do NOT use shell or file tools. "
            "(b) ONLY include real people with a full first and last name verbatim in search results—NEVER use placeholders like 'Talent Team' or initial-only last names like 'David A.'. "
            "(c) STRICTLY EXCLUDE Sales, Field Applications, Account Executives, GTM, CRO, CFO, Finance, Customer Success, Support, Marketing, Legal, Board Directors, and current Interns. "
            "(d) Populate each contact's `location` with their verified city/state/country (or 'Unknown' if unverified); exclude out-of-region people."
        )

        def _run_agy_once(prompt_text: str, use_saved_conv: bool = True) -> dict[str, Any]:
            with _CONV_SERIAL_LOCK:
                saved_conv_id = (
                    CONV_ID_FILE.read_text(encoding="utf-8").strip()
                    if use_saved_conv and CONV_ID_FILE.exists()
                    else None
                )
                returncode, stdout, stderr = _run_agy_subprocess(agy_bin, prompt_text, conv_id=saved_conv_id)

                # Self-heal if saved conversation expired or hit context limits
                if returncode != 0 and saved_conv_id:
                    try:
                        CONV_ID_FILE.unlink(missing_ok=True)
                    except Exception:
                        pass
                    returncode, stdout, stderr = _run_agy_subprocess(agy_bin, prompt_text, conv_id=None)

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

                return unwrap_agy_json(stdout)

        def _merge_and_process(payload_dict: dict[str, Any], theorg_list: list[dict[str, Any]], org_count: int) -> dict[str, Any]:
            merged = list(payload_dict.get("contacts") or []) + list(theorg_list)
            data = dict(payload_dict)
            data["contacts"] = merged
            data["_target_title"] = clean_title
            data["_team_keywords"] = list(nq.team_terms)
            if org_count:
                data["_theorg_size"] = org_count
            return _post_process_payload(
                data,
                company=clean_company,
                location=effective_location,
                apply_url=apply_url,
            )

        raw_payload = _run_agy_once(prompt, use_saved_conv=True)
        theorg_contacts, org_size = _fetch_theorg_bundle(
            clean_company,
            clean_title,
            effective_location,
            team_keywords=team_keywords,
        )
        result = _merge_and_process(raw_payload, theorg_contacts, org_size)

        if not result["contacts"]:
            fallback_prompt = (
                f'Find up to 6 real, named people at "{clean_company}"{loc_clause} ({region_rule}). '
                "Prefer Software/Systems/AI/Research Engineers, Engineering Managers, or University/Technical Recruiters. "
                "Run at most 2 search_web calls (keep queries simple without `-exclusions` or parentheses): "
                f'(1) query="{clean_company} {loc_hint} Engineer OR Manager site:theorg.com"; '
                f'(2) query="{clean_company} {loc_hint} Software OR Engineering Manager OR Recruiter". '
                "Populate each contact's `team`, `source_url`, `location`, `linkedin_url`, and `match_hook`. "
                "STRICT RULES: ONLY include real people with full first and last names from search results (never Interns or Sales)."
            )
            retry_payload = _run_agy_once(fallback_prompt, use_saved_conv=False)
            result = _merge_and_process(retry_payload, theorg_contacts, org_size)

        if effective_location and effective_location.lower() not in _PLACEHOLDER_LOCATIONS:
            result["resolved_location"] = effective_location
        return result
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
