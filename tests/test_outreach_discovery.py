"""Tests for agy-backed applied-job contact & email discovery."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

import outreach_discovery as od


def test_canonicalize_linkedin_url():
    assert od.canonicalize_linkedin_url("https://www.linkedin.com/in/jane-doe/?trk=abc") == "https://www.linkedin.com/in/jane-doe"
    assert od.canonicalize_linkedin_url("https://ca.linkedin.com/in/john_smith/") == "https://www.linkedin.com/in/john_smith"
    assert od.canonicalize_linkedin_url("https://www.linkedin.com/company/snowflake") is None
    assert od.canonicalize_linkedin_url("https://www.linkedin.com/jobs/view/123") is None


def test_unwrap_agy_json_variants():
    payload = {"company_domain": "snowflake.com", "public_emails": [], "contacts": []}
    assert od.unwrap_agy_json(json.dumps(payload)) == payload
    wrapped = {"structured_output": payload}
    assert od.unwrap_agy_json(json.dumps(wrapped)) == payload
    fenced = {"result": f"```json\n{json.dumps(payload)}\n```"}
    assert od.unwrap_agy_json(json.dumps(fenced)) == payload


def test_post_process_dedupes_and_caps_emails():
    raw = {
        "company_domain": "https://www.snowflake.com/careers",
        "public_emails": ["University@Snowflake.com", "not-an-email"],
        "contacts": [
            {
                "name": "Alice Recruiter",
                "role_title": "University Recruiter",
                "category": "recruiter",
                "linkedin_url": "https://www.linkedin.com/in/alice-rec/",
                "match_hook": "University hiring",
            },
            {
                "name": "Alice Duplicate",
                "role_title": "Recruiter",
                "category": "recruiter",
                "linkedin_url": "https://ca.linkedin.com/in/alice-rec",
            },
            {
                "name": "Bob Manager",
                "role_title": "Engineering Manager",
                "category": "hiring_manager",
                "linkedin_url": "https://www.linkedin.com/company/snowflake",
            },
        ],
    }
    with patch("outreach_discovery.has_valid_mx", return_value=True):
        processed = od._post_process_payload(raw, company="Snowflake")

    assert processed["company_domain"] == "snowflake.com"
    assert len(processed["contacts"]) == 2
    assert processed["contacts"][0]["linkedin_url"] == "https://www.linkedin.com/in/alice-rec"
    assert processed["contacts"][1]["linkedin_url"].startswith("https://www.linkedin.com/search/results/people/")
    assert len(processed["outreach_emails"]) == 2
    assert processed["outreach_emails"][0]["email"] == "university@snowflake.com"
    assert processed["outreach_emails"][0]["confidence"] == "publicly_listed"
    assert processed["outreach_emails"][1]["confidence"] == "pattern_inferred"


def test_discover_missing_agy_raises_503():
    with patch("outreach_discovery.find_agy_binary", return_value=None):
        with pytest.raises(od.OutreachDiscoveryError) as exc_info:
            od.discover_contacts_for_job("Snowflake", "Software Engineer Intern")
    assert exc_info.value.status_code == 503


def test_discover_timeout_kills_process_group():
    mock_proc = MagicMock()
    mock_proc.pid = 99999
    mock_proc.communicate.side_effect = subprocess.TimeoutExpired(cmd="agy", timeout=30)

    with (
        patch("outreach_discovery.find_agy_binary", return_value="/usr/local/bin/agy"),
        patch("outreach_discovery.subprocess.Popen", return_value=mock_proc),
        patch("outreach_discovery.os.killpg") as mock_killpg,
    ):
        with pytest.raises(od.OutreachDiscoveryError) as exc_info:
            od.discover_contacts_for_job("Snowflake", "Software Engineer Intern")

    assert exc_info.value.status_code == 504
    mock_killpg.assert_called_once()


def test_extract_role_and_location_hints():
    rec, dom, loc = od._extract_role_and_location_hints(
        "Software Engineer Intern - AI / ML",
        "Menlo Park, CA, Bellevue, WA",
    )
    assert "University Recruiter" in rec
    assert "AI" in dom and "Machine Learning" in dom
    assert loc == "Menlo Park"

    rec2, dom2, loc2 = od._extract_role_and_location_hints(
        "Embedded Firmware Engineer",
        "Remote / Specified",
    )
    assert "Technical Recruiter" in rec2
    assert "Embedded" in dom2 and "Firmware" in dom2
    assert loc2 == "United States OR Canada"


def test_post_process_filters_non_na_when_na_target():
    raw = {
        "company_domain": "amazon.com",
        "public_emails": [],
        "contacts": [
            {
                "name": "Kriti Nirmal",
                "role_title": "Campus Recruiter - Bangalore, India",
                "category": "recruiter",
                "match_hook": "Campus Recruiter in Bangalore, India",
            },
            {
                "name": "Alex Seattle",
                "role_title": "University Recruiter",
                "category": "recruiter",
                "match_hook": "University Recruiter in Seattle, WA",
            },
        ],
    }
    with patch("outreach_discovery.has_valid_mx", return_value=True):
        processed = od._post_process_payload(raw, company="Amazon", location="Seattle, WA")
    assert len(processed["contacts"]) == 1
    assert processed["contacts"][0]["name"] == "Alex Seattle"

    non_na_raw = {
        "company_domain": "arm.com",
        "public_emails": [],
        "contacts": [
            {
                "name": "Sam London",
                "role_title": "University Recruiter - London, UK",
                "category": "recruiter",
                "match_hook": "University Recruiter in London, United Kingdom",
            }
        ],
    }
    with patch("outreach_discovery.has_valid_mx", return_value=True):
        processed_uk = od._post_process_payload(non_na_raw, company="Arm", location="London, UK")
    assert len(processed_uk["contacts"]) == 1
    assert processed_uk["contacts"][0]["name"] == "Sam London"


def test_discover_reuses_single_conversation_id(tmp_path):
    conv_file = tmp_path / "conv_id"
    calls = []

    def fake_run(agy_bin, prompt, conv_id=None):
        calls.append(conv_id)
        payload = {
            "conversation_id": "conv-shared-123",
            "structured_output": {
                "company_domain": "snowflake.com",
                "public_emails": [],
                "contacts": [],
            },
        }
        return 0, json.dumps(payload), ""

    with (
        patch("outreach_discovery.CONV_ID_FILE", conv_file),
        patch("outreach_discovery.find_agy_binary", return_value="/usr/local/bin/agy"),
        patch("outreach_discovery._run_agy_subprocess", side_effect=fake_run),
        patch("outreach_discovery._fetch_theorg_contacts", return_value=[]),
        patch("outreach_discovery.has_valid_mx", return_value=False),
    ):
        od.discover_contacts_for_job("Snowflake", "SWE Intern", "Menlo Park, CA")
        od.discover_contacts_for_job("Amazon", "SDE Intern", "Seattle, WA")

    assert calls == [None, "conv-shared-123"]
    assert conv_file.read_text() == "conv-shared-123"


def test_rejects_placeholder_and_initial_names_and_strips_suffixes():
    raw = {
        "company_domain": "roblox.com",
        "public_emails": [],
        "contacts": [
            {
                "name": "University Talent Acquisition Team",
                "role_title": "University Recruiter",
                "category": "recruiter",
                "location": "San Mateo, CA",
            },
            {
                "name": "David A.",
                "role_title": "Software Development Manager",
                "category": "hiring_manager",
                "location": "Seattle, WA",
            },
            {
                "name": "Erica Snow, PhD",
                "role_title": "Senior Director of People, Early Career Recruiting",
                "category": "recruiter",
                "location": "San Mateo, CA",
            },
        ],
    }
    with patch("outreach_discovery.has_valid_mx", return_value=True):
        processed = od._post_process_payload(raw, company="Roblox", location="San Mateo, CA")

    assert len(processed["contacts"]) == 1
    assert processed["contacts"][0]["name"] == "Erica Snow, PhD"
    assert processed["contacts"][0]["email"] == "erica.snow@roblox.com"


def test_filters_unrelated_roles_and_unverified_locations_and_ranks_metro():
    raw = {
        "_target_title": "Software Engineer Intern",
        "company_domain": "coderabbit.ai",
        "public_emails": [],
        "contacts": [
            {
                "name": "Matthew Mulqueen",
                "role_title": "Chief Revenue Officer",
                "category": "hiring_manager",
                "location": "San Francisco, CA",
            },
            {
                "name": "Alex Berkenkamp",
                "role_title": "Chief Financial Officer",
                "category": "hiring_manager",
                "location": "San Francisco, CA",
            },
            {
                "name": "Tristan Tsang",
                "role_title": "Software Engineer Intern",
                "category": "engineer",
                "location": "San Francisco, CA",
            },
            {
                "name": "Mystery Person",
                "role_title": "Staff Software Engineer",
                "category": "engineer",
                "location": "Unknown",
            },
            {
                "name": "Gurinder Singh",
                "role_title": "Senior Software Engineer",
                "category": "engineer",
                "location": "Canada",
            },
            {
                "name": "Brian Hoang",
                "role_title": "Senior Software Engineer",
                "category": "engineer",
                "location": "San Francisco, California, United States",
            },
        ],
    }
    with patch("outreach_discovery.has_valid_mx", return_value=False):
        processed = od._post_process_payload(raw, company="CodeRabbit", location="SF")

    names = [c["name"] for c in processed["contacts"]]
    assert names == ["Brian Hoang", "Gurinder Singh"]


def test_extract_role_hints_uses_word_boundaries():
    _, dom, _ = od._extract_role_and_location_hints("Retail Operations Analyst", "SF")
    assert "AI" not in dom
    assert dom == "Software"


def test_fetch_theorg_contacts_filters_non_na_and_sales():
    org_props = {
        "__APOLLO_STATE__": {
            "LightPosition:1": {"fullName": "Rohit Khanna", "role": "VP Of Engineering & Site Leader", "slug": "rohit-khanna"},
            "LightPosition:2": {"fullName": "Matthew Mulqueen", "role": "Chief Revenue Officer", "slug": "matthew-mulqueen"},
            "LightPosition:3": {"fullName": "Brian Hoang", "role": "Senior Software Engineer", "slug": "brian-hoang"},
            "LightPosition:4": {"fullName": "Suzie Ng", "role": "Director of People", "slug": "suzie-ng"},
        }
    }
    person_pages = {
        "rohit-khanna": {
            "initialPosition": {
                "locationV2": {"countryIso": "IN", "locationString": "Bengaluru, Karnataka, India"},
                "teams": [],
            }
        },
        "brian-hoang": {
            "initialPosition": {
                "locationV2": {"countryIso": "US", "locationString": "San Francisco, California, United States"},
                "teams": [{"name": "Software Development"}],
            }
        },
        "suzie-ng": {
            "initialPosition": {
                "locationV2": {"countryIso": "US", "locationString": "San Francisco, California, United States"},
                "teams": [{"name": "Human Resources"}],
            }
        },
    }

    def fake_next(url: str, timeout: float = 3.5):
        if url.endswith("/org/coderabbit"):
            return org_props
        slug = url.rsplit("/", 1)[-1]
        return person_pages.get(slug, {})

    with patch("outreach_discovery._fetch_theorg_next_data", side_effect=fake_next):
        results = od._fetch_theorg_contacts("CodeRabbit", "Software Engineer Intern", "SF")

    names = {r["name"] for r in results}
    assert names == {"Brian Hoang", "Suzie Ng"}
    assert "Rohit Khanna" not in names
    assert "Matthew Mulqueen" not in names


def test_run_agy_subprocess_uses_hydrogen_medium_without_conflicting_effort(monkeypatch):
    monkeypatch.delenv("ANUBIS_OUTREACH_AGY_MODEL", raising=False)
    monkeypatch.delenv("ANUBIS_OUTREACH_AGY_EFFORT", raising=False)
    captured = {}

    class FakeProc:
        returncode = 0

        def communicate(self, timeout=50):
            return '{"status": "SUCCESS"}', ""

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return FakeProc()

    with patch("outreach_discovery.subprocess.Popen", side_effect=fake_popen):
        rc, _, _ = od._run_agy_subprocess("/usr/local/bin/agy", "find contacts")

    assert rc == 0
    assert "--model" in captured["cmd"]
    idx = captured["cmd"].index("--model")
    assert captured["cmd"][idx + 1] == "gemini-4-hydrogen-medium"
    assert "--effort" not in captured["cmd"]
