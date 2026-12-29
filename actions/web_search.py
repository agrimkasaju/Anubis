#web_search.py
import urllib.parse
import webbrowser
import json
import sys
from pathlib import Path

import re
from datetime import datetime

current_date = datetime.now().strftime("%B %Y")

system_prompt = (
    f"You are a web search summarizer. The current date is {current_date}. "
    "Do NOT claim dates in 2026 are in the future. Analyze the provided search results and summarize them directly. "
    "CRITICAL: DO NOT use <think> tags. Do not explain your reasoning. Output ONLY the final summary."
)

def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR        = _get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"


def _get_api_key() -> str:
    with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


def _gemini_search(query: str) -> str:
    from google import genai
    from config import get_gemini_model, get_gemini_config

    client   = genai.Client(api_key=_get_api_key())
    response = client.models.generate_content(
        model=get_gemini_model(),
        contents=query,
        config=get_gemini_config(tools=[{"google_search": {}}]),
    )

    text = ""
    for part in response.candidates[0].content.parts:
        if hasattr(part, "text") and part.text:
            text += part.text

    text = text.strip()
    if not text:
        raise ValueError("Gemini returned an empty response.")
    return text


def _ddg_search(query: str, max_results: int = 6) -> list[dict]:
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS

    def _execute_search(q: str, backend: str | None = None) -> list[dict]:
        found = []
        with DDGS() as ddgs:
            if backend:
                try:
                    raw_iter = ddgs.text(q, max_results=max_results, backend=backend)
                except TypeError:
                    raw_iter = ddgs.text(q, max_results=max_results)
            else:
                raw_iter = ddgs.text(q, max_results=max_results)
            for r in raw_iter or []:
                found.append({
                    "title":   r.get("title",  ""),
                    "snippet": r.get("body",   ""),
                    "url":     r.get("href",   ""),
                })
        return found

    def _has_http_url(items: list[dict]) -> bool:
        return any(
            str(it.get("url") or "").strip().lower().startswith(("http://", "https://"))
            for it in items
        )

    def _filter_http_if_any(items: list[dict]) -> list[dict]:
        http_only = [
            it for it in items
            if str(it.get("url") or "").strip().lower().startswith(("http://", "https://"))
        ]
        return http_only if http_only else items

    results: list[dict] = []
    fallback_non_http: list[dict] = []
    for backend in (None, "html", "lite", "yahoo", "bing"):
        try:
            results = _execute_search(query, backend=backend)
        except Exception as e:
            label = backend or "default"
            print(f"[WebSearch] DDG search ({label}) for {query!r} failed: {e}")
            results = []
        if results:
            if _has_http_url(results):
                return _filter_http_if_any(results)
            if not fallback_non_http:
                fallback_non_http = results

    if fallback_non_http:
        return fallback_non_http

    simplified = re.sub(r'["\':?!@#$%^&*()]', ' ', query).strip()
    simplified = " ".join(simplified.split()[:8])
    if simplified and simplified.lower() != query.lower():
        try:
            results = _execute_search(simplified)
            print(f"[WebSearch] Fallback search for {simplified!r} retrieved {len(results)} results.")
        except Exception as e2:
            print(f"[WebSearch] Fallback search failed: {e2}")

    return results


def _format_ddg(query: str, results: list[dict]) -> str:
    if not results:
        return f"No results found for: {query}"

    lines = [f"Search results for: {query}\n"]
    for i, r in enumerate(results, 1):
        if r.get("title"):   lines.append(f"{i}. {r['title']}")
        if r.get("snippet"): lines.append(f"   {r['snippet']}")
        if r.get("url"):     lines.append(f"   {r['url']}")
        lines.append("")
    return "\n".join(lines).strip()

def _compare(items: list[str], aspect: str) -> str:
    query = (
        f"Compare {', '.join(items)} in terms of {aspect}. "
        "Give specific facts and data."
    )
    try:
        return _gemini_search(query)
    except Exception as e:
        print(f"[WebSearch] ⚠️ Gemini compare failed: {e} — falling back to DDG")

    # DDG fallback: fetch results per item and merge
    all_results: dict[str, list] = {}
    for item in items:
        try:
            all_results[item] = _ddg_search(f"{item} {aspect}", max_results=3)
        except Exception:
            all_results[item] = []

    lines = [f"Comparison — {aspect.upper()}", "─" * 40]
    for item in items:
        lines.append(f"\n▸ {item}")
        for r in all_results.get(item, [])[:2]:
            if r.get("snippet"):
                lines.append(f"  • {r['snippet']}")
    return "\n".join(lines)

_LAST_WEB_RESULTS: list[dict[str, str]] = []


def web_search(
    parameters:     dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    global _LAST_WEB_RESULTS
    from core.noiro_tools import (
        _build_direct_browser_search_url,
        _filter_and_rank_search_results,
        clean_link_search_query,
        extract_links_from_search_results,
        match_recent_link,
        open_public_url_in_browser,
        wants_browser_open,
    )

    params = parameters or {}
    query  = str(params.get("query") or "").strip()
    mode   = str(params.get("mode") or "search").lower().strip()
    items  = params.get("items", [])
    aspect = str(params.get("aspect") or "general").strip() or "general"
    want_open = (
        bool(params.get("open_browser"))
        or mode == "open_browser"
        or wants_browser_open(query)
    )

    if items and mode not in ("compare", "open_browser"):
        mode = "compare"

    # Pull up a cached result directly when requested without a fresh search topic
    cleaned_open_q = clean_link_search_query(query) if query else ""
    if mode == "open_browser" or (want_open and _LAST_WEB_RESULTS and not cleaned_open_q):
        if _LAST_WEB_RESULTS:
            target = (match_recent_link(query, _LAST_WEB_RESULTS) if query else None) or _LAST_WEB_RESULTS[0]
            ok, reason = open_public_url_in_browser(target["url"])
            title_lbl = target.get("title") or target.get("domain") or "the web result"
            if ok:
                if player:
                    player.write_log(f"[Search] Opened {title_lbl}")
                return f"Opened {title_lbl} in your browser, sir."
            return f"I couldn't open the browser automatically ({reason}), sir."
        if not query:
            return "I don't have a recent web result saved to pull up yet, sir. Tell me what to search first."

    if not query and not items:
        return "Please provide a search query, sir."

    if want_open and _LAST_WEB_RESULTS and wants_browser_open(query):
        matched_cached = match_recent_link(query, _LAST_WEB_RESULTS)
        if matched_cached and matched_cached.get("url"):
            # Only short-circuit for explicit deictics/domain refs like "open the Reuters result"
            if (
                not cleaned_open_q
                or re.fullmatch(
                    r"(?:it|that|this|the|first|1st|second|2nd|third|3rd|web\s+results?|results?|link|url|article|page|site)",
                    cleaned_open_q,
                    re.IGNORECASE,
                )
            ):
                ok, reason = open_public_url_in_browser(matched_cached["url"])
                title_lbl = matched_cached.get("title") or matched_cached.get("domain") or "the web result"
                if ok:
                    return f"Opened {title_lbl} in your browser, sir."
                return f"I couldn't open the browser automatically ({reason}), sir."

    search_q = cleaned_open_q if (want_open and cleaned_open_q) else query

    if want_open:
        direct = _build_direct_browser_search_url(query, force_open=True)
        if direct is None and search_q and search_q != query:
            direct = _build_direct_browser_search_url(search_q, force_open=True)
        if direct is not None:
            ok, err_reason = open_public_url_in_browser(direct["url"])
            _LAST_WEB_RESULTS = [direct]
            if player:
                player.write_log(f"[Search] Opened {direct['title']}")
            if ok:
                return f"Opened {direct['title']} in your browser, sir."
            return f"I couldn't open the browser automatically ({err_reason}), sir."

    if player:
        player.write_log(f"[Search] {search_q or ', '.join(items)}")

    print(f"[WebSearch] 🔍 Query: {search_q!r}  Mode: {mode}  open_browser={want_open}")

    # 1. Scrape live DuckDuckGo results (no unsolicited browser launch or raw URL log spam)
    search_snippets = ""
    extracted_links: list[dict[str, str]] = []
    try:
        results = _filter_and_rank_search_results(search_q, _ddg_search(search_q, max_results=5))
        search_snippets = _format_ddg(search_q, results)
        extracted_links = extract_links_from_search_results(results, max_links=5)
        if extracted_links:
            _LAST_WEB_RESULTS = extracted_links
        print(f"[WebSearch] 📡 Scraped {len(results)} live search snippets.")
    except Exception as e:
        print(f"[WebSearch] ⚠️ DDG search failed: {e}")

    # 2. Open top verified public result ONLY when explicitly asked to pull up/open in browser
    opened_title = ""
    if want_open:
        target_url = (
            extracted_links[0]["url"]
            if extracted_links
            else f"https://duckduckgo.com/?q={urllib.parse.quote(search_q)}"
        )
        ok, err_reason = open_public_url_in_browser(target_url)
        if ok:
            opened_title = (
                extracted_links[0].get("title") or extracted_links[0].get("domain")
                if extracted_links
                else f"DuckDuckGo search for {search_q}"
            )
            print(f"[WebSearch] 🌐 Opened verified page in browser: {opened_title}")
        else:
            print(f"[WebSearch] ⚠️ Failed to open browser: {err_reason}")

    # 3. Summarize the actual search results with OpenRouter (without raw URLs in desktop output)
    current_date_str = datetime.now().strftime("%B %d, %Y")
    system_prompt = (
        f"You are a real-time web search summarizer. Today's date is {current_date_str}. "
        "Summarize the answer clearly and concisely based STRICTLY on the provided search results. "
        "Do NOT include raw URLs (http/https links) in your response. "
        "DO NOT use <think> tags. Output only the concise answer."
    )

    opened_note = (
        f"\nNOTE: You have already opened '{opened_title}' in the user's browser.\n"
        if opened_title
        else ""
    )
    prompt = (
        f"User Query: {search_q}\n\n"
        f"Live Web Search Results:\n{search_snippets if search_snippets else 'No live search results could be retrieved from search engines.'}\n"
        f"{opened_note}\n"
        "Provide a concise summary answering the user query without raw URLs. "
        "If search results are present, base your answer directly on them. "
        "If no live results are present, answer using your broad knowledge base to give a helpful explanation while noting that live search results were not available:"
    )

    try:
        from or_client import client
        result = client.chat(
            prompt,
            system=system_prompt
        )
        # Strip out any rogue <think>...</think> tags
        clean_result = re.sub(r'<think>.*?</think>', '', result, flags=re.DOTALL).strip()
        print("[WebSearch] ✅ Summarized live web search successfully.")
        return clean_result or result
    except Exception as e:
        print(f"[WebSearch] ⚠️ OpenRouter summarizer failed ({e}) — returning raw snippets...")
        return (
            f"Opened {opened_title} in your browser, sir."
            if opened_title
            else (search_snippets or "Sir, I was unable to retrieve live web results at this moment.")
        )