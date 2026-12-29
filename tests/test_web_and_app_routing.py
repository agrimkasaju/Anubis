"""Regression tests for native Vivaldi launching, stock app routing, direct web intents, Wikipedia demotion, open_app, and loop guard."""

from __future__ import annotations

import os
import sys

import pytest

ANUBIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ANUBIS_DIR not in sys.path:
    sys.path.insert(0, ANUBIS_DIR)


def test_cat_pics_routes_to_google_images_in_both_orion_and_noiro(monkeypatch):
    import actions.web_search as ws
    from core.noiro_tools import (
        _build_direct_browser_search_url,
        clean_link_search_query,
        resolve_noiro_tool_context,
        wants_browser_open,
    )

    # 1. Noiro natural phrasings all trigger wants_browser_open & Google Images
    for phrase in (
        "cat pics",
        "show me cat pics",
        "open cat pics",
        "show me cat pictures",
        "show me cat pics in the browser",
        "Pull up cat images in Google.",
    ):
        assert wants_browser_open(phrase) is True, f"Expected wants_browser_open=True for {phrase!r}"
        direct = _build_direct_browser_search_url(phrase)
        assert direct is not None, f"Expected direct URL for {phrase!r}"
        assert direct["url"] == "https://www.google.com/search?tbm=isch&q=cat", (
            f"Unexpected URL for {phrase!r}: {direct['url']}"
        )

    assert clean_link_search_query("go to the web and show me cats") == "cats"

    # 2. Full Noiro resolve_noiro_tool_context opens Google Images (never Wikipedia)
    opened_noiro: list[str] = []
    monkeypatch.setattr("core.noiro_tools.open_public_url_in_browser", lambda u: (opened_noiro.append(u) or True, "vivaldi"))
    monkeypatch.setattr(
        "actions.web_search._ddg_search",
        lambda *a, **kw: pytest.fail("DDG text search should not run for direct cat pics ask"),
    )
    payload, label = resolve_noiro_tool_context(
        "show me cat pics",
        [],
        noiro_client_obj=object(),
        stock_fn=lambda *a, **kw: "",
        ddg_search_fn=lambda *a, **kw: [],
        format_ddg_fn=lambda *a, **kw: "",
        allow_open_browser=True,
        desktop_mode=True,
    )
    assert opened_noiro == ["https://www.google.com/search?tbm=isch&q=cat"]
    assert label == "search_url:https://www.google.com/search?tbm=isch&q=cat"
    assert "Google Images" in payload

    # 3. Orion web_search(query="cat pics", open_browser=True) opens Google Images directly
    opened_orion: list[str] = []
    monkeypatch.setattr("core.noiro_tools.open_public_url_in_browser", lambda u: (opened_orion.append(u) or True, "vivaldi"))
    res = ws.web_search({"query": "cat pics", "open_browser": True})
    assert opened_orion == ["https://www.google.com/search?tbm=isch&q=cat"]
    assert "Google Images" in res


def test_wikipedia_demoted_for_non_encyclopedia_queries_but_kept_for_definitions():
    from core.noiro_tools import _filter_and_rank_search_results

    sample = [
        {"title": "Cat - Wikipedia", "url": "https://en.wikipedia.org/wiki/Cat"},
        {"title": "Petfinder Cat Adoption", "url": "https://www.petfinder.com/cats"},
        {"title": "Forums: Cat care", "url": "https://forums.example.com/cats"},
    ]

    ranked_general = _filter_and_rank_search_results("cats", sample)
    assert ranked_general[0]["url"] == "https://www.petfinder.com/cats"
    assert ranked_general[-1]["url"] in {
        "https://en.wikipedia.org/wiki/Cat",
        "https://forums.example.com/cats",
    }

    ranked_wiki = _filter_and_rank_search_results("what is a cat wikipedia", sample)
    assert ranked_wiki[0]["url"] == "https://en.wikipedia.org/wiki/Cat"


def test_direct_site_video_shopping_maps_routing():
    from core.noiro_tools import _build_direct_browser_search_url, wants_browser_open

    cases = [
        ("go to youtube", "https://www.youtube.com/"),
        ("open reddit", "https://www.reddit.com/"),
        ("watch dune trailer on youtube", "https://www.youtube.com/results?search_query=dune+trailer"),
        ("buy mechanical keyboard on amazon", "https://www.amazon.com/s?k=mechanical+keyboard"),
        ("directions to ottawa airport", "https://www.google.com/maps/search/?api=1&query=ottawa+airport"),
    ]
    for phrase, expected_url in cases:
        assert wants_browser_open(phrase) is True, phrase
        direct = _build_direct_browser_search_url(phrase)
        assert direct is not None, phrase
        assert direct["url"] == expected_url, (phrase, direct["url"])


def test_stock_analyzer_opens_without_ticker(monkeypatch):
    import actions.stock_actions as sa
    from core.noiro_tools import resolve_noiro_tool_context

    opened: list[bool] = []
    monkeypatch.setattr(sa, "ensure_llm_connected", lambda: True)
    monkeypatch.setattr(sa, "open_dashboard", lambda: opened.append(True))

    # Orion ticker-free launch opens Stock Analyzer web app
    msg = sa.get_stock_analysis("", launch_browser=True)
    assert opened == [True]
    assert "Stock Analyzer" in msg

    # Existing invalid-ticker error path for launch_browser=False stays intact
    data, err = sa.fetch_stock_analysis_data("", launch_browser=False)
    assert data is None
    assert "valid stock ticker" in (err or "").lower()

    # Noiro "let's go analyze stocks" opens Stock Analyzer web app
    opened.clear()
    payload, label = resolve_noiro_tool_context(
        "let's go analyze stocks",
        [],
        noiro_client_obj=object(),
        stock_fn=sa.get_stock_analysis,
        ddg_search_fn=lambda *a, **kw: [],
        format_ddg_fn=lambda *a, **kw: "",
        allow_open_browser=True,
        desktop_mode=True,
    )
    assert opened == [True]
    assert label == "stock_app:open"
    assert "Stock Analyzer" in payload


def test_open_app_strict_normalization_and_browser_alias():
    from actions.open_app import _normalize

    assert _normalize("browser") == "vivaldi"
    assert _normalize("vivaldi") == "vivaldi"
    assert _normalize("terminal") == "cosmic-term"
    assert _normalize("x") == "x"
    assert _normalize("google") == "google"
    assert _normalize("leetcode") == "leetcode"
    assert _normalize("wordpress") == "wordpress"


def test_tool_loop_guard_blocks_identical_and_pingpong():
    from core.loop_guard import ToolLoopGuard

    guard = ToolLoopGuard(window_sec=20.0, max_identical=2)
    assert guard.check("open_app", {"app_name": "Vivaldi"}, now=100.0) is None
    assert guard.check("open_app", {"app_name": "Vivaldi"}, now=101.0) is None
    msg = guard.check("open_app", {"app_name": "Vivaldi"}, now=102.0)
    assert msg is not None and "Loop guard" in msg

    guard2 = ToolLoopGuard(window_sec=20.0, max_identical=5)
    assert guard2.check("open_app", {"app_name": "Vivaldi"}, now=10.0) is None
    assert guard2.check("browser_control", {"action": "go_to"}, now=11.0) is None
    assert guard2.check("open_app", {"app_name": "Vivaldi"}, now=12.0) is None
    pp_msg = guard2.check("browser_control", {"action": "go_to"}, now=13.0)
    assert pp_msg is not None and "ping-pong" in pp_msg.lower()


def test_ddg_search_skips_relative_brave_urls_and_falls_back_to_http_backend(monkeypatch):
    import sys
    import types
    import actions.web_search as ws

    calls: list[str | None] = []

    class _FakeDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def text(self, q, max_results=6, backend=None):
            calls.append(backend)
            if backend is None:
                return [
                    {"title": "Brave Redirect", "body": "snippet", "href": "/go/v1/abc123"},
                ]
            if backend == "html":
                return [
                    {"title": "How to Fix a Router", "body": "Restart it", "href": "https://www.pcmag.com/how-to/fix-router"},
                ]
            return []

    monkeypatch.setitem(sys.modules, "ddgs", types.SimpleNamespace(DDGS=_FakeDDGS))
    results = ws._ddg_search("fix a router", max_results=5)
    assert calls == [None, "html"]
    assert len(results) == 1
    assert results[0]["url"] == "https://www.pcmag.com/how-to/fix-router"


def test_noiro_router_transcript_exact_regression(monkeypatch):
    from core.noiro_tools import clean_link_search_query, resolve_noiro_tool_context

    assert clean_link_search_query("Pull up the web result to fix a router.") == "fix a router"
    assert (
        clean_link_search_query("No, just pull up a web result for how to fix a router, please.")
        == "how to fix a router"
    )
    assert (
        clean_link_search_query("Wow. Like, show it to me. Show me where you got this information from.")
        == ""
    )

    seen_queries: list[str] = []
    opened_urls: list[str] = []
    monkeypatch.setattr(
        "core.noiro_tools.open_public_url_in_browser",
        lambda u: (True, "vivaldi"),
    )

    def _fake_ddg(q, max_results=5):
        seen_queries.append(q)
        return [
            {
                "title": "How to Fix a Router",
                "snippet": "Check cables and power cycle.",
                "url": "https://www.pcmag.com/how-to/fix-a-router",
            }
        ]

    # Turn 1 with Turn 0 garbage search history must NOT prepend Turn 0's filler
    turn0_history = [
        {"role": "assistant", "content": "[Tool Context (search:Wow. Like, show it to me. Show me)]"}
    ]
    opened_out_1: list[str] = []
    payload1, _ = resolve_noiro_tool_context(
        "Pull up the web result to fix a router.",
        turn0_history,
        noiro_client_obj=object(),
        stock_fn=lambda *a, **kw: "",
        ddg_search_fn=_fake_ddg,
        format_ddg_fn=lambda q, r: "\n".join(x["title"] for x in r),
        allow_open_browser=True,
        desktop_mode=True,
        opened_urls_out=opened_out_1,
    )
    assert seen_queries[-1] == "fix a router"
    assert opened_out_1 == ["https://www.pcmag.com/how-to/fix-a-router"]
    assert "already opened the page in the user's browser" in payload1

    # Turn 2 corrective phrasing cleans query and opens browser
    opened_out_2: list[str] = []
    payload2, _ = resolve_noiro_tool_context(
        "No, just pull up a web result for how to fix a router, please.",
        [],
        noiro_client_obj=object(),
        stock_fn=lambda *a, **kw: "",
        ddg_search_fn=_fake_ddg,
        format_ddg_fn=lambda q, r: "\n".join(x["title"] for x in r),
        allow_open_browser=True,
        desktop_mode=True,
        opened_urls_out=opened_out_2,
    )
    assert seen_queries[-1] == "how to fix a router"
    assert opened_out_2 == ["https://www.pcmag.com/how-to/fix-a-router"]
    assert "already opened the page in the user's browser" in payload2


def test_noiro_step_a3_opens_google_search_fallback_when_ddg_returns_no_http_links(monkeypatch):
    from core.noiro_tools import resolve_noiro_tool_context

    monkeypatch.setattr("core.noiro_tools.open_public_url_in_browser", lambda u: (True, "vivaldi"))
    opened_out: list[str] = []
    payload, _ = resolve_noiro_tool_context(
        "No, just pull up a web result for how to fix a router, please.",
        [],
        noiro_client_obj=object(),
        stock_fn=lambda *a, **kw: "",
        ddg_search_fn=lambda q, max_results=5: [{"title": "Rel", "snippet": "s", "url": "/go/v1/xyz"}],
        format_ddg_fn=lambda q, r: "Rel",
        allow_open_browser=True,
        desktop_mode=True,
        opened_urls_out=opened_out,
    )
    assert opened_out == ["https://www.google.com/search?q=how+to+fix+a+router"]
    assert "already opened the page in the user's browser" in payload


def test_negated_browser_open_blocks_dont_but_allows_corrective_clauses():
    from core.noiro_tools import wants_browser_open

    for neg in (
        "don't pull up a web result",
        "don't open the link",
        "do not pull it up",
        "You didn't go to that web result.",
    ):
        assert wants_browser_open(neg) is False, f"Expected False for {neg!r}"

    for pos in (
        "No, don't just tell me, pull up a web result",
        "No, don't show me text, pull up the link",
        "Show me web result to fix a router",
        "Actually, show me a web result for how to fix a router",
        "Bring up a web result for how to fix a router",
    ):
        assert wants_browser_open(pos) is True, f"Expected True for {pos!r}"


def test_noiro_browser_open_failure_reports_honestly(monkeypatch):
    from core.noiro_tools import resolve_noiro_tool_context

    monkeypatch.setattr("core.noiro_tools.open_public_url_in_browser", lambda u: (False, "no browser"))
    opened_out: list[str] = []
    payload, _ = resolve_noiro_tool_context(
        "Pull up the web result to fix a router.",
        [],
        noiro_client_obj=object(),
        stock_fn=lambda *a, **kw: "",
        ddg_search_fn=lambda q, max_results=5: [
            {"title": "Router Guide", "snippet": "Reboot.", "url": "https://example.com/router"}
        ],
        format_ddg_fn=lambda q, r: "Router Guide",
        allow_open_browser=True,
        desktop_mode=True,
        opened_urls_out=opened_out,
    )
    assert opened_out == []
    assert "already opened" not in payload
    assert "Opened verified page" not in payload
