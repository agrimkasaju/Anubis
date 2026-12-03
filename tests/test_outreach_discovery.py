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
    by_name = {c["name"]: c for c in processed["contacts"]}
    assert processed["contacts"][0]["name"] == "Bob Manager"
    assert processed["contacts"][0]["best_target"] is True
    assert by_name["Alice Recruiter"]["linkedin_url"] == "https://www.linkedin.com/in/alice-rec"
    assert by_name["Bob Manager"]["linkedin_url"].startswith("https://www.linkedin.com/search/results/people/")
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
                "contacts": [
                    {
                        "name": "Alex Smith",
                        "role_title": "Software Engineer",
                        "location": "Menlo Park, CA",
                    }
                ],
            },
        }
        return 0, json.dumps(payload), ""

    with (
        patch("outreach_discovery.CONV_ID_FILE", conv_file),
        patch("outreach_discovery.find_agy_binary", return_value="/usr/local/bin/agy"),
        patch("outreach_discovery._run_agy_subprocess", side_effect=fake_run),
        patch("outreach_discovery._fetch_theorg_bundle", return_value=([], 0)),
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

    with (
        patch("outreach_discovery._fetch_theorg_next_data", side_effect=fake_next),
        patch("outreach_discovery._theorg_city_search_candidates", return_value=[]),
    ):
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


@pytest.mark.parametrize(
    "role_title,is_startup,expected",
    [
        ("Chief People Officer", False, ("leadership", "HR Leadership")),
        ("Director of People", False, ("leadership", "HR Leadership")),
        ("Head of People", True, ("leadership", "HR Leadership")),
        ("Senior Director of People, Early Career Recruiting", False, ("recruiter", "Recruiter (HR)")),
        ("University Recruiter", False, ("recruiter", "Recruiter (HR)")),
        ("Campus Recruiter", False, ("recruiter", "Recruiter (HR)")),
        ("Manager and Recruiting Lead for Early Career Talent", False, ("recruiter", "Recruiter (HR)")),
        ("Technical Recruiter", False, ("recruiter", "Recruiter (HR)")),
        ("Director of Product", False, None),
        ("Senior Field Applications Engineering Manager", False, None),
        ("Chief Security Officer & Head of Product Security", False, ("leadership", "Leadership")),
        ("President and Chief Technology and Products Officer", False, ("leadership", "Leadership")),
        ("Senior Vice President, Software Engineering", False, ("leadership", "Leadership")),
        ("Co-Founder & CEO", True, ("leadership", "Founder")),
        ("Co-Founder & CEO", False, ("leadership", "Leadership")),
        ("VP Of Engineering & Site Leader", False, ("leadership", "Leadership")),
        ("Engineering Manager", False, ("hiring_manager", "Hiring Manager")),
        ("Software Development Manager", False, ("hiring_manager", "Hiring Manager")),
        ("Director of Engineering", False, ("hiring_manager", "Hiring Manager")),
        ("Staff Software Engineer / Engineering Manager", False, ("hiring_manager", "Hiring Manager")),
        ("Principal Software Engineer", False, ("engineer", "Team Engineer")),
        ("Staff Software Engineer", False, ("engineer", "Team Engineer")),
        ("Senior System Software Engineer", False, ("engineer", "Team Engineer")),
        ("Software Engineer", False, ("engineer", "Team Engineer")),
        ("Member of Technical Staff", False, ("engineer", "Team Engineer")),
        ("Staff Design Validation Product Engineer", False, ("engineer", "Team Engineer")),
        ("Applied AI Research Scientist", False, ("engineer", "Team Engineer")),
    ],
)
def test_classify_persona_table(role_title, is_startup, expected):
    assert od.classify_persona(role_title, target_title="Software Engineer Intern", is_startup=is_startup) == expected


def test_normalize_search_role_strips_intern_and_keeps_team():
    nq = od.normalize_search_role(
        "Software Development Engineer Intern - Artificial General Intelligence (Summer 2027) [REQ-42]"
    )
    assert nq.level == "early_career"
    assert nq.core_role == "Software Development Engineer"
    assert "Artificial General Intelligence" in nq.team_terms
    assert "AGI" in nq.team_terms

    nq2 = od.normalize_search_role("Co-op Software Engineer - Distributed Storage", team_keywords=["Storage Engine", "Software"])
    assert nq2.level == "early_career"
    assert "Storage Engine" in nq2.team_terms
    assert "Software" not in nq2.team_terms


def test_ranking_and_slots_prioritize_relatable_engineers_and_backups():
    micron_raw = {
        "_target_title": "Product Development AI Intern",
        "_is_startup": False,
        "company_domain": "micron.com",
        "public_emails": [],
        "contacts": [
            {"name": "Scott DeBoer", "role_title": "President and Chief Technology and Products Officer", "category": "hiring_manager", "location": "Boise, ID"},
            {"name": "April Arnzen", "role_title": "Chief People Officer", "category": "recruiter", "location": "Boise, ID"},
            {"name": "Field Lead", "role_title": "Senior Field Applications Engineering Manager", "category": "hiring_manager", "location": "Boise, ID"},
            {"name": "Dana Chen", "role_title": "Principal AI Engineer", "category": "engineer", "location": "Boise, ID"},
            {"name": "Evan Brooks", "role_title": "Senior AI Software Engineer", "category": "engineer", "location": "Boise, ID", "linkedin_url": "https://www.linkedin.com/in/evan-brooks"},
            {"name": "Nina Patel", "role_title": "AI Engineering Manager", "category": "hiring_manager", "location": "Boise, ID"},
            {"name": "Hannah Kim", "role_title": "University Recruiter", "category": "recruiter", "location": "Boise, ID"},
        ],
    }
    with patch("outreach_discovery.has_valid_mx", return_value=False):
        res = od._post_process_payload(micron_raw, company="Micron", location="Boise, ID")

    contacts = res["contacts"]
    assert len(contacts) == 4
    # Relatable Senior/Staff engineer beats Principal and C-suite; slots keep 2 engineers + 1 EM + 1 HR
    assert contacts[0]["name"] == "Evan Brooks"
    assert contacts[0]["best_target"] is True
    assert contacts[0]["why"]
    assert [c["category"] for c in contacts] == ["engineer", "engineer", "hiring_manager", "recruiter"]
    assert all(c["best_target"] is (i == 0) for i, c in enumerate(contacts))
    assert "Scott DeBoer" not in [c["name"] for c in contacts]
    assert "Field Lead" not in [c["name"] for c in contacts]


def test_canadian_location_scoring_beats_california_hq():
    nvidia_raw = {
        "_target_title": "Deep Learning Applied Research Intern",
        "_is_startup": False,
        "company_domain": "nvidia.com",
        "public_emails": [],
        "contacts": [
            {"name": "Dwight Diercks", "role_title": "Senior Vice President, Software Engineering", "location": "Saratoga, California, United States"},
            {"name": "Mehrzad Samadi", "role_title": "Principal Software Engineer", "location": "San Jose, California, United States"},
            {"name": "shanbin ke", "role_title": "Software Engineer", "location": "Santa Clara, California, United States"},
            {"name": "Liam Tremblay", "role_title": "Senior Deep Learning Research Engineer", "location": "Markham, Ontario, Canada"},
            {"name": "Nadia Patel", "role_title": "Deep Learning Engineering Manager", "location": "Toronto, ON, Canada"},
            {"name": "Claire Gagnon", "role_title": "University Recruiter", "location": "Toronto, Canada"},
        ],
    }
    with patch("outreach_discovery.has_valid_mx", return_value=False):
        res = od._post_process_payload(nvidia_raw, company="NVIDIA", location="Toronto, ON, Canada")

    contacts = res["contacts"]
    assert contacts[0]["name"] == "Liam Tremblay"
    assert contacts[0]["best_target"] is True
    assert contacts[0]["category"] == "engineer"
    assert [c["name"] for c in contacts[:3]] == ["Liam Tremblay", "shanbin ke", "Nadia Patel"]
    assert contacts[3]["name"] == "Claire Gagnon"
    assert "Dwight Diercks" not in [c["name"] for c in contacts]


def test_large_company_does_not_pad_slots_with_executive_when_engineers_exist():
    raw = {
        "_target_title": "Software Development Engineer Intern",
        "_is_startup": False,
        "company_domain": "amazon.com",
        "public_emails": [],
        "contacts": [
            {"name": "Hari Yerramsetti", "role_title": "Software Development Engineer", "location": "Greater Seattle Area"},
            {"name": "Rahman Gahramanov", "role_title": "Software Development Engineer", "location": "Greater Seattle Area"},
            {"name": "Paul Kotas", "role_title": "Senior VP, Amazon Ads & IMDb", "location": "Seattle, Washington"},
        ],
    }
    with patch("outreach_discovery.has_valid_mx", return_value=False):
        res = od._post_process_payload(raw, company="Amazon", location="Seattle, WA")

    names = [c["name"] for c in res["contacts"]]
    assert names == ["Hari Yerramsetti", "Rahman Gahramanov"]
    assert "Paul Kotas" not in names


def test_theorg_city_search_hydrates_current_role_for_toronto():
    ddg_hits = [
        {
            "title": "Shang Wang - Manager, AI Systems Software at Nvidia | The Org",
            "url": "https://theorg.com/org/nvidia/org-chart/shang-wang",
            "snippet": "Greater Toronto Area, Canada",
        },
        {
            "title": "Jake Harwood - Senior Staff Software Architect at Nvidia | The Org",
            "url": "https://theorg.com/org/nvidia/org-chart/jake-harwood",
            "snippet": "Toronto, Ontario, Canada",
        },
    ]

    def fake_next(url: str, timeout: float = 3.5):
        if url.endswith("/org/nvidia"):
            return {
                "__APOLLO_STATE__": {
                    "LightPosition:1": {
                        "fullName": "Dwight Diercks",
                        "role": "Senior Vice President, Software Engineering",
                        "slug": "dwight-diercks",
                    }
                }
            }
        if url.endswith("/shang-wang"):
            return {
                "initialPosition": {
                    "fullName": "Shang Wang",
                    "currentRole": "Manager, AI Systems Software",
                    "locationV2": {"countryIso": "CA", "locationString": "Greater Toronto Area, Canada"},
                    "teams": [{"name": "Artificial Intelligence Development"}],
                }
            }
        if url.endswith("/jake-harwood"):
            return {
                "initialPosition": {
                    "fullName": "Jake Harwood",
                    "currentRole": "Senior Staff Software Architect",
                    "locationV2": {"countryIso": "CA", "locationString": "Toronto, Ontario, Canada"},
                    "teams": [{"name": "Architecture Solutions"}],
                }
            }
        return {
            "initialPosition": {
                "fullName": "Dwight Diercks",
                "currentRole": "Senior Vice President, Software Engineering",
                "locationV2": {"countryIso": "US", "locationString": "Saratoga, California, United States"},
            }
        }

    with (
        patch("actions.web_search._ddg_search", return_value=ddg_hits),
        patch("outreach_discovery._fetch_theorg_next_data", side_effect=fake_next),
    ):
        contacts, org_size = od._fetch_theorg_bundle(
            "NVIDIA",
            target_title="Deep Learning Applied Research Intern",
            target_location="Toronto, ON, Canada",
        )

    assert org_size == 1
    by_name = {c["name"]: c for c in contacts}
    assert "Shang Wang" in by_name
    assert by_name["Shang Wang"]["category"] == "hiring_manager"
    assert "Jake Harwood" in by_name
    assert by_name["Jake Harwood"]["category"] == "engineer"
    assert "Dwight Diercks" not in by_name


def test_resolve_theorg_slug_fails_fast_on_403():
    import urllib.error

    err_403 = urllib.error.HTTPError("https://theorg.com/org/micron-technology", 403, "Forbidden", {}, None)
    with (
        patch("outreach_discovery._fetch_theorg_next_data", side_effect=err_403),
        patch("actions.web_search._ddg_search", side_effect=AssertionError("should not fall back to DDG on 403")),
    ):
        slug, props = od._resolve_theorg_slug("Micron Technology")

    assert slug is None
    assert props == {}


def test_discover_serializes_shared_conversation_calls(tmp_path):
    import concurrent.futures
    import threading
    import time

    conv_file = tmp_path / "conv_id"
    lock = threading.Lock()
    state = {"active": 0, "max_active": 0}

    def fake_run(agy_bin, prompt, conv_id=None):
        with lock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        try:
            time.sleep(0.05)
            payload = {
                "conversation_id": "conv-serial-1",
                "structured_output": {
                    "company_domain": "example.com",
                    "public_emails": [],
                    "contacts": [
                        {"name": "Jane Doe", "role_title": "Software Engineer", "location": "Boise, ID"}
                    ],
                },
            }
            return 0, json.dumps(payload), ""
        finally:
            with lock:
                state["active"] -= 1

    with (
        patch("outreach_discovery.CONV_ID_FILE", conv_file),
        patch("outreach_discovery.find_agy_binary", return_value="/usr/local/bin/agy"),
        patch("outreach_discovery._run_agy_subprocess", side_effect=fake_run),
        patch("outreach_discovery._fetch_theorg_bundle", return_value=([], 0)),
        patch("outreach_discovery.has_valid_mx", return_value=False),
    ):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(od.discover_contacts_for_job, "NVIDIA", "SWE Intern", "Santa Clara, CA")
            f2 = pool.submit(od.discover_contacts_for_job, "Micron Technology", "AI Intern", "Boise, ID")
            r1 = f1.result(timeout=5)
            r2 = f2.result(timeout=5)

    assert state["max_active"] == 1
    assert len(r1["contacts"]) == 1
    assert len(r2["contacts"]) == 1


def test_discover_retries_once_when_first_pass_returns_zero_contacts(tmp_path):
    conv_file = tmp_path / "conv_id"
    conv_file.write_text("stale-conv-id", encoding="utf-8")
    seen_convs = []

    def fake_run(agy_bin, prompt, conv_id=None):
        seen_convs.append(conv_id)
        if len(seen_convs) == 1:
            return 0, json.dumps({
                "conversation_id": "stale-conv-id",
                "structured_output": {"company_domain": "micron.com", "public_emails": [], "contacts": []},
            }), ""
        return 0, json.dumps({
            "conversation_id": "fresh-conv-id",
            "structured_output": {
                "company_domain": "micron.com",
                "public_emails": [],
                "contacts": [
                    {
                        "name": "Varun Pavagada Matha",
                        "role_title": "Staff Design Validation Product Engineer",
                        "location": "Boise, ID",
                    }
                ],
            },
        }), ""

    with (
        patch("outreach_discovery.CONV_ID_FILE", conv_file),
        patch("outreach_discovery.find_agy_binary", return_value="/usr/local/bin/agy"),
        patch("outreach_discovery._run_agy_subprocess", side_effect=fake_run),
        patch("outreach_discovery._fetch_theorg_bundle", return_value=([], 0)),
        patch("outreach_discovery.has_valid_mx", return_value=False),
    ):
        res = od.discover_contacts_for_job("Micron Technology", "Product Development AI Intern", "Boise, ID")

    assert seen_convs == ["stale-conv-id", None]
    assert len(res["contacts"]) == 1
    assert res["contacts"][0]["name"] == "Varun Pavagada Matha"
    assert res["contacts"][0]["category"] == "engineer"
    assert conv_file.read_text() == "fresh-conv-id"


def test_resolve_effective_location_from_workday_url_and_description():
    assert od.resolve_effective_location(
        "Remote / Specified",
        apply_url="https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/Canada-Toronto/Deep-Learning-Software-Engineering-Intern---Summer-2027_JR2028999-1",
        description_excerpt="Location: Canada, Toronto, Canada We are now looking",
    ) == "Toronto, Canada"

    assert od.resolve_effective_location(
        "",
        apply_url="https://lumentum.wd5.myworkdayjobs.com/LITE/job/USA---CA---San-Jose-Ridder/Internship---Data-Science_JR123",
    ) == "San Jose, CA, USA"

    assert od.resolve_effective_location(
        "",
        apply_url="https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/US-CA-Santa-Clara/AI-Intern_JR2030517",
    ) == "Santa Clara, CA, US"

    assert od.resolve_effective_location(
        "",
        apply_url="https://micron.wd1.myworkdayjobs.com/External/job/Boise-ID---Main-Site/Intern---Product-Development-AI_JR116871",
    ) == "Boise, ID"

    assert od.resolve_effective_location(
        "Remote / Specified",
        apply_url="https://example.com/jobs/1",
        description_excerpt="Overview: Location: Canada, Toronto, Canada We are now looking",
    ) == "Toronto, Canada"

    assert od.resolve_effective_location(
        "Seattle, WA",
        apply_url="https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/Canada-Toronto/SDE-Intern",
    ) == "Seattle, WA"


def test_reprocess_cached_contacts_upgrades_v1_without_network():
    v1_entry = {
        "company": "Amazon",
        "title": "Software Development Engineer Intern - Artificial General Intelligence",
        "location": "Seattle, WA",
        "company_domain": "amazon.com",
        "outreach_emails": [{"email": "university@amazon.com", "confidence": "publicly_listed"}],
        "contacts": [
            {"name": "Rohit Sharma", "role_title": "Principal Software Engineer", "category": "engineer", "location": "Seattle, WA", "linkedin_url": "https://www.linkedin.com/in/rohit-sharma"},
            {"name": "Tara Lee", "role_title": "Staff Software Engineer - AGI", "category": "engineer", "location": "Seattle, WA", "linkedin_url": "https://www.linkedin.com/in/tara-lee"},
            {"name": "Priya Nair", "role_title": "Software Development Manager", "category": "hiring_manager", "location": "Seattle, WA", "linkedin_url": "https://www.linkedin.com/in/priya-nair"},
            {"name": "Jordan Kim", "role_title": "University Recruiter", "category": "recruiter", "location": "Seattle, WA", "linkedin_url": "https://www.linkedin.com/in/jordan-kim"},
        ],
    }
    with patch("outreach_discovery.has_valid_mx", side_effect=AssertionError("should not run dig MX")):
        upgraded = od.reprocess_cached_contacts(v1_entry)

    assert upgraded["outreach_schema_version"] == 2
    assert upgraded["contacts"][0]["name"] == "Tara Lee"
    assert upgraded["contacts"][0]["best_target"] is True
    assert "AGI" in upgraded["contacts"][0]["why"]
