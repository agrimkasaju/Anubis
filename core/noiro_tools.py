"""Read-only Stock Analyzer, Web Search, and SSRF-safe Web Scraper tools for Noiro."""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import socket
import subprocess
import webbrowser
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import httpx

COMPANY_TICKERS: dict[str, str] = {
    "nvidia": "NVDA",
    "nvda": "NVDA",
    "apple": "AAPL",
    "aapl": "AAPL",
    "microsoft": "MSFT",
    "msft": "MSFT",
    "google": "GOOGL",
    "alphabet": "GOOGL",
    "googl": "GOOGL",
    "amazon": "AMZN",
    "amzn": "AMZN",
    "meta": "META",
    "facebook": "META",
    "tesla": "TSLA",
    "tsla": "TSLA",
    "amd": "AMD",
    "intel": "INTC",
    "intc": "INTC",
    "palantir": "PLTR",
    "pltr": "PLTR",
    "broadcom": "AVGO",
    "avgo": "AVGO",
    "netflix": "NFLX",
    "nflx": "NFLX",
    "qualcomm": "QCOM",
    "qcom": "QCOM",
    "arm": "ARM",
    "tsmc": "TSM",
    "oracle": "ORCL",
    "orcl": "ORCL",
    "salesforce": "CRM",
    "adobe": "ADBE",
    "adbe": "ADBE",
    "uber": "UBER",
    "airbnb": "ABNB",
    "abnb": "ABNB",
    "shopify": "SHOP",
    "coinbase": "COIN",
    "robinhood": "HOOD",
    "spotify": "SPOT",
    "disney": "DIS",
    "boeing": "BA",
    "jpmorgan": "JPM",
    "visa": "V",
    "mastercard": "MA",
    "walmart": "WMT",
    "costco": "COST",
    "micron": "MU",
    "supermicro": "SMCI",
    "smci": "SMCI",
    "cloudflare": "NET",
    "crowdstrike": "CRWD",
    "crwd": "CRWD",
    "snowflake": "SNOW",
    "datadog": "DDOG",
    "sofi": "SOFI",
    "gamestop": "GME",
    "spy": "SPY",
    "qqq": "QQQ",
    "bitcoin": "BTC-USD",
    "ethereum": "ETH-USD",
    "solana": "SOL-USD",
}


def _build_ticker_company_names() -> dict[str, str]:
    best: dict[str, str] = {}
    for name, sym in COMPANY_TICKERS.items():
        if name.upper() == sym:
            continue
        prev = best.get(sym, "")
        if len(name) > len(prev):
            best[sym] = "NVIDIA" if name == "nvidia" else name.title()
    return best


_TICKER_COMPANY_NAMES: dict[str, str] = _build_ticker_company_names()

NOIRO_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_stock_analysis",
            "description": (
                "Run the user's stock analyzer for a stock or crypto ticker symbol "
                "(e.g. NVDA, AAPL, TSLA, CRWD, BTC-USD) to get current price, 2-week range, news call, and verdict."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Ticker symbol in uppercase, e.g. NVDA, AAPL, MSFT, CRWD.",
                    }
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search and scrape live web results for recent news, headlines, current facts, or research topics."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Focused web search query string.",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scrape_webpage",
            "description": "Fetch and extract clean readable text from a specific public http/https webpage URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full public http or https URL to scrape.",
                    }
                },
                "required": ["url"],
            },
        },
    },
]

_STOCK_STOPWORDS = frozenset({
    "THE", "MY", "THIS", "THAT", "FOR", "ON", "OF", "TO", "IN", "ME", "IT", "IS", "ARE",
    "DO", "YOU", "HAVE", "ACCESS", "STOCK", "STOCKS", "SHARE", "SHARES", "TICKER",
    "ANALYZER", "ANALYSIS", "PRICE", "PRICES", "MARKET", "MARKETS", "NEWS", "HOW",
    "WHAT", "WHICH", "WHEN", "WHERE", "WHY", "CAN", "COULD", "WOULD", "PLEASE",
    "RUN", "CHECK", "ANALYZE", "ANALYSE", "PULL", "SHOW", "GET", "ABOUT", "DOING",
    "TODAY", "RECENT", "LATEST", "VIDEO", "MEAN", "LIKE", "GIVE", "TELL", "YOUR",
    "MINE", "AN", "AND", "OR", "BE", "NOIRO", "ORION",
})

_META_CAPABILITY_RE = re.compile(
    r"\b(?:do|does|did|don'?t|can|can'?t|won'?t)\s+you\s+(?:even\s+|really\s+)?have\s+"
    r"(?:access\s+to\s+|the\s+|a\s+)?(?:my\s+)?(?:stock\s+analyzer|web|internet|search|scraper|tools?)\b",
    re.IGNORECASE,
)
_FLIGHT_GUARD_RE = re.compile(r"\bflights?\b", re.IGNORECASE)
_STOCK_INTENT_RE = re.compile(
    r"\b(?:stocks?|shares?|ticker|stock\s+analy[sz](?:e|er|is)|analy[sz]e\s+.{0,30}\bstock)\b",
    re.IGNORECASE,
)
_STOCK_VERB_RE = re.compile(r"\b(?:analy[sz]e|check|run|pull|evaluate|show|look\s+at)\b", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
_EXPLICIT_SEARCH_RE = re.compile(
    r"^(?:/search|search(?:\s+the\s+web)?(?:\s+for)?|look\s+up|google|web\s+search(?:\s+for)?|scrape(?:\s+the\s+web)?\s+for)\s+(.+)$",
    re.IGNORECASE,
)
_LIVE_NEWS_RE = re.compile(
    r"\b(?:new|recent|latest|today'?s|current|breaking|live)\b.{0,45}\b"
    r"(?:news|headlines?|catalysts?|risks?|concerns?|headwinds?|scandals?|allegations?|lawsuits?|"
    r"updates?|events?|price|earnings|release|status|vulnerabilit(?:y|ies)|security|outage|score|results?)\b",
    re.IGNORECASE,
)
_FOLLOWUP_WEB_RESEARCH_RE = re.compile(
    r"\b(?:catalysts?|risks?|concerns?|headwinds?|scandals?|allegations?|lawsuits?|geopolitical|accounting|"
    r"news|headlines?|updates?|dig\s+deeper|more\s+details?|scrape\s+(?:the\s+)?web|"
    r"check\s+(?:the\s+)?web|search\s+(?:the\s+)?web)\b",
    re.IGNORECASE,
)
_NEWS_ABOUT_RE = re.compile(
    r"\b(?:news|headlines)\s+(?:about|on|for)\s+(.+)$",
    re.IGNORECASE,
)
_WHAT_HAPPENED_RE = re.compile(
    r"\bwhat\s+happened\s+(?:today|recently|with|to)\s+(.+)$",
    re.IGNORECASE,
)
_TOOL_DECISION_HINT_RE = re.compile(
    r"\b(?:stocks?|shares?|ticker|earnings|market\s+cap|valuation|price\s+of|scrape|webpage|website|article|"
    r"latest|recent|news|headlines|catalysts?|scandals?|allegations?|lawsuits?|"
    r"docs|documentation|github|reddit|youtube|"
    r"currently|today|who\s+won|score|weather\s+in)\b",
    re.IGNORECASE,
)


class _HtmlTextExtractor(HTMLParser):
    """Strips boilerplate tags and extracts title plus readable body text."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "footer", "header"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.body_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif t == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        clean = " ".join(data.split())
        if not clean:
            return
        if self._in_title and self._skip_depth == 0:
            self.title_parts.append(clean)
        elif self._skip_depth == 0:
            self.body_parts.append(clean)


def _is_public_url(url: str) -> tuple[bool, str]:
    """Allows only public http/https URLs; blocks loopback, private, link-local, and metadata IPs."""
    try:
        parsed = urlparse(url.strip())
    except Exception as exc:
        return False, f"Invalid URL: {exc}"

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"Unsupported URL scheme '{scheme or 'none'}' (only http/https allowed)."

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL is missing a hostname."

    if host in ("localhost", "ip6-localhost") or host.endswith(".local"):
        return False, f"Blocked non-public host '{host}'."

    port = parsed.port or (443 if scheme == "https" else 80)

    def _check_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )

    # Check literal IP directly before DNS resolution.
    try:
        lit_ip = ipaddress.ip_address(host.strip("[]"))
        if not _check_ip(lit_ip):
            return False, f"Blocked non-public IP address '{host}'."
        return True, "ok"
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return False, f"DNS resolution failed for '{host}': {exc}"

    if not infos:
        return False, f"No network address resolved for '{host}'."

    for _fam, _type, _proto, _canon, sockaddr in infos:
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return False, f"Invalid resolved address for '{host}'."
        if not _check_ip(ip_obj):
            return False, f"Blocked non-public resolved address '{ip_str}' for '{host}'."
    return True, "ok"


def open_public_url_in_browser(url: str) -> tuple[bool, str]:
    """Safely opens a validated public http/https URL in Vivaldi, xdg-open, or webbrowser."""
    target = (url or "").strip()
    allowed, reason = _is_public_url(target)
    if not allowed:
        return False, reason

    vivaldi_bin = shutil.which("vivaldi") or shutil.which("vivaldi-stable") or "/usr/bin/vivaldi"
    try:
        if vivaldi_bin and os.path.exists(vivaldi_bin):
            subprocess.Popen(
                [vivaldi_bin, target],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True, "vivaldi"
        xdg_bin = shutil.which("xdg-open")
        if xdg_bin:
            subprocess.Popen(
                [xdg_bin, target],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True, "xdg-open"
        if webbrowser.open_new_tab(target):
            return True, "webbrowser"
        return False, "No desktop browser launcher available."
    except Exception as exc:
        return False, str(exc)


_AD_URL_MARKERS = ("bing.com/aclick", "googleadservices.com", "doubleclick.net")


def _extract_domain(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except Exception:
        host = ""
    if host.startswith("www."):
        host = host[4:]
    return host


def extract_links_from_search_results(
    results: list[dict[str, Any]], max_links: int = 5
) -> list[dict[str, str]]:
    """Extracts deduplicated public http/https links with title, domain, and snippet."""
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in results or []:
        if not isinstance(item, dict):
            continue
        raw_url = str(item.get("url") or item.get("href") or "").strip()
        if not raw_url.lower().startswith(("http://", "https://")):
            continue
        low_u = raw_url.lower()
        if any(ad in low_u for ad in _AD_URL_MARKERS):
            continue
        if raw_url in seen:
            continue
        seen.add(raw_url)
        domain = _extract_domain(raw_url)
        title = " ".join(str(item.get("title") or "").split()).strip() or domain or raw_url
        snippet = " ".join(str(item.get("snippet") or item.get("body") or "").split()).strip()
        links.append(
            {
                "title": title[:160],
                "url": raw_url,
                "domain": domain,
                "snippet": snippet[:220],
            }
        )
        if len(links) >= max_links:
            break
    return links


_BROWSER_OPEN_RE = re.compile(
    r"(?:"
    r"\b(?:open|show(?:\s+me)?|pull\s+up|bring\s+up|load)\b.{0,70}\bin\s+(?:my|the)\s+browser\b"
    r"|\bpull\s+(?:it\s+)?up\b"
    r"|\b(?:open|show(?:\s+me)?)\s+(?:the\s+)?(?:web\s+)?results?\b"
    r"|\bgo\s+to\b.{0,70}\band\s+show(?:\s+me)?\b"
    r"|\bopen\s+(?:that|this|the|my|first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th)?\s*(?:[A-Za-z0-9.\-]+\s+){0,2}"
    r"(?:link|url|article|page|site|website|chart|dashboard|flight|tracker)\b"
    r"|\b(?:open|visit|go\s+to|pull\s+up)\s+https?://"
    r"|\btake\s+me\s+to\b"
    r"|\bopen\s+it\b"
    r")",
    re.IGNORECASE,
)

_DIRECT_LINK_RE = re.compile(
    r"(?:"
    r"\blink\s+me(?:\s+to|\s+(?:a|an|the|some|this|that))?\b"
    r"|\b(?:point|direct|navigate|guide)\s+me\s+to\b"
    r"|\b(?:share|post|put)\s+(?:a|an|the|some|this|that)?\s*(?:direct\s+)?(?:link|url)s?\b"
    r"|\b(?:give|send|get|find|grab|fetch|provide|drop)\s+me\s+(?:a|an|the|some|this|that)?\s*"
    r"(?:direct\s+)?(?:link|url|website|site|page|webpage|article|source)s?\b"
    r"|\b(?:direct\s+)?(?:link|url)\s+(?:for|to)\b"
    r"|\bshow\s+me\s+(?:the|a|this|that)\s+(?:direct\s+)?(?:link|url)s?\b"
    r"|\b(?:where(?:'s|\s+is)|what(?:'s|\s+is))\s+(?:a|the)\s+(?:direct\s+)?(?:link|url|website|site|page)\b"
    r")",
    re.IGNORECASE,
)

_DEICTIC_ONLY_RE = re.compile(
    r"^(?:that|this|the|it|one|that\s+one|the\s+one|"
    r"(?:that|this|the|first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th)?\s*"
    r"(?:web\s+results?|results?|link|url|article|page|site|website|source|option))$",
    re.IGNORECASE,
)

_LINK_FILLER_TOKENS = frozenset({
    "the", "a", "an", "to", "for", "of", "on", "in", "my", "this", "that", "it",
    "link", "links", "url", "urls", "article", "page", "site", "website", "source",
    "browser", "open", "show", "me", "give", "send", "direct", "pull", "up", "go",
    "please", "can", "could", "you", "one", "first", "1st", "second", "2nd",
    "third", "3rd", "fourth", "4th", "fifth", "5th", "find", "get", "check",
})


def wants_browser_open(clean_msg: str) -> bool:
    """Returns True when the user explicitly asks to open or show content in the browser."""
    return bool(_BROWSER_OPEN_RE.search(clean_msg or ""))


def wants_direct_link(clean_msg: str) -> bool:
    """Returns True when the user explicitly asks for a link or URL."""
    return bool(_DIRECT_LINK_RE.search(clean_msg or ""))


def clean_link_search_query(clean_msg: str) -> str:
    """Strips link/browser request framing so the remainder is a clean search query."""
    q = (clean_msg or "").strip()
    if not q:
        return ""
    q = re.sub(
        r"^(?:can\s+you\s+|could\s+you\s+|would\s+you\s+|please\s+|hey\s+(?:noiro|orion)[,\s]+)+",
        "",
        q,
        flags=re.IGNORECASE,
    )
    q = re.sub(
        r"^(?:/search|search(?:\s+the\s+web)?(?:\s+for)?|web\s+search(?:\s+for)?|"
        r"scrape(?:\s+the\s+web)?\s+for|look\s+up|google|"
        r"link\s+me(?:\s+to|\s+(?:a|an|the|some|this|that)\s*(?:direct\s+)?(?:link|url|website|site|page|webpage|article|source)s?\s*(?:to|for|about|on)?)?|"
        r"(?:point|direct|navigate|guide|take)\s+me\s+to|"
        r"(?:share|post|put)\s+(?:a|an|the|some|this|that)?\s*(?:direct\s+)?(?:link|url)s?\s*(?:to|for|about|on)?|"
        r"(?:give|send|get|find|grab|fetch|provide|drop)\s+me\s+(?:a|an|the|some|this|that)?\s*"
        r"(?:direct\s+)?(?:link|url|website|site|page|webpage|article|source)s?\s*(?:to|for|about|on)?|"
        r"(?:where(?:'s|\s+is)|what(?:'s|\s+is))\s+(?:a|the)\s+(?:direct\s+)?(?:link|url|website|site|page)\s*(?:for|to|about)?|"
        r"show\s+me\s+(?:the|a|this|that)\s+(?:direct\s+)?(?:link|url)s?\s*(?:for|to)?|"
        r"go\s+to\s+|open\s+|pull\s+up\s+|bring\s+up\s+)",
        "",
        q,
        flags=re.IGNORECASE,
    )
    q = re.sub(
        r"\s*(?:\band\s+show(?:\s+me)?(?:\s+it)?(?:\s+in\s+(?:my|the)\s+browser)?|"
        r"\bin\s+(?:my|the)\s+browser)\s*$",
        "",
        q,
        flags=re.IGNORECASE,
    )
    q = re.sub(r"^(?:the|a|an)\s+", "", q.strip(), flags=re.IGNORECASE)
    q = re.sub(r"\s+", " ", q).strip(" ?.!,")
    return q


def match_recent_link(
    clean_msg: str, recent_links: list[dict[str, str]] | None
) -> dict[str, str] | None:
    """Matches ordinal, domain/keyword follow-ups, or bare deictic link references against recent_links."""
    if not recent_links:
        return None
    msg = (clean_msg or "").strip()
    if not msg:
        return None
    low = msg.lower()

    ordinals = [
        (r"\b(?:first|1st)\b", 0),
        (r"\b(?:second|2nd)\b", 1),
        (r"\b(?:third|3rd)\b", 2),
        (r"\b(?:fourth|4th)\b", 3),
        (r"\b(?:fifth|5th)\b", 4),
    ]
    for pat, idx in ordinals:
        if re.search(pat, low) and idx < len(recent_links):
            return recent_links[idx]

    # Domain match (e.g. "open the Reuters link" matches reuters.com)
    for item in recent_links:
        domain = str(item.get("domain") or "").lower()
        if not domain:
            continue
        root = domain.split(".")[0]
        if domain in low or (len(root) >= 3 and re.search(rf"\b{re.escape(root)}\b", low)):
            return item

    # Bare deictic reference (e.g. "open that link", "give me the link", "open it")
    cleaned = clean_link_search_query(msg)
    if not cleaned or _DEICTIC_ONLY_RE.fullmatch(cleaned):
        return recent_links[0]

    # Strict token overlap against title/domain: every meaningful content token must match
    content_tokens = [
        tok for tok in re.findall(r"[a-z0-9]{3,}", cleaned.lower())
        if tok not in _LINK_FILLER_TOKENS
    ]
    if not content_tokens:
        return recent_links[0]

    best_item: dict[str, str] | None = None
    best_hits = 0
    for item in recent_links:
        hay = f"{item.get('title', '')} {item.get('domain', '')} {item.get('snippet', '')}".lower()
        hits = sum(1 for tok in content_tokens if tok in hay)
        if hits == len(content_tokens) and hits > best_hits:
            best_hits = hits
            best_item = item
    return best_item


def _build_stock_links(symbol: str) -> list[dict[str, str]]:
    """Builds verified public quote/chart URLs for stock/crypto symbols."""
    sym = re.sub(r"[^A-Za-z0-9.\-]", "", (symbol or "").strip().upper())
    if not sym:
        return []
    return [
        {
            "title": f"{sym} Live Chart — TradingView",
            "url": f"https://www.tradingview.com/symbols/{sym}/",
            "domain": "tradingview.com",
            "snippet": f"Interactive chart and technicals for {sym}.",
        },
        {
            "title": f"{sym} Quote & News — Yahoo Finance",
            "url": f"https://finance.yahoo.com/quote/{sym}/",
            "domain": "finance.yahoo.com",
            "snippet": f"Market quote, financials, and latest headlines for {sym}.",
        },
    ]


def scrape_webpage(url: str, max_chars: int = 3800, timeout: float = 8.0) -> str:
    """Safely fetches a public HTTP/HTTPS webpage, follows checked redirects, and extracts clean text."""
    cur_url = (url or "").strip()
    if not cur_url:
        return "Scrape error: empty URL."

    max_bytes = 512 * 1024
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Anubis/1.0",
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
    }

    try:
        with httpx.Client(follow_redirects=False, timeout=httpx.Timeout(timeout, connect=min(4.0, timeout)), headers=headers) as client:
            resp: httpx.Response | None = None
            for _hop in range(5):
                allowed, reason = _is_public_url(cur_url)
                if not allowed:
                    return f"Scrape blocked ({reason})"
                resp = client.get(cur_url)
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location", "").strip()
                    if not loc:
                        break
                    cur_url = urljoin(cur_url, loc)
                    continue
                break

            if resp is None:
                return "Scrape error: no response received."
            if resp.status_code >= 400:
                return f"Scrape error: HTTP {resp.status_code} from {cur_url}"

            raw_bytes = resp.content[:max_bytes]
            encoding = resp.encoding or "utf-8"
            html_text = raw_bytes.decode(encoding, errors="replace")
    except Exception as exc:
        return f"Scrape error for {cur_url}: {exc}"

    ctype = (resp.headers.get("content-type") or "").lower()
    if "html" in ctype or "<html" in html_text[:500].lower() or "<body" in html_text[:1500].lower():
        parser = _HtmlTextExtractor()
        try:
            parser.feed(html_text)
            parser.close()
        except Exception:
            pass
        title = " ".join(parser.title_parts).strip()
        body = re.sub(r"\s+", " ", " ".join(parser.body_parts)).strip()
        if not body:
            body = re.sub(r"<[^>]+>", " ", html_text)
            body = re.sub(r"\s+", " ", body).strip()
        prefix = f"URL: {cur_url}\nTitle: {title}\n\n" if title else f"URL: {cur_url}\n\n"
        out = f"{prefix}{body}".strip()
    else:
        body = re.sub(r"\s+", " ", html_text).strip()
        out = f"URL: {cur_url}\n\n{body}".strip()

    if len(out) > max_chars:
        out = out[: max_chars - 3].rstrip() + "..."
    return out or f"URL: {cur_url} (empty page)"


def extract_noiro_scrape_url(clean_msg: str) -> str | None:
    """Extracts explicit `/scrape <url>` or raw http(s) URL from a user message."""
    msg = (clean_msg or "").strip()
    if not msg:
        return None
    m_cmd = re.match(r"^/scrape\s+(\S+)", msg, re.IGNORECASE)
    if m_cmd:
        return m_cmd.group(1).strip().rstrip(".,!?;:")
    m_url = _URL_RE.search(msg)
    if m_url:
        return m_url.group(0).strip().rstrip(".,!?;:")
    return None


def _is_meta_capability_question(clean_msg: str) -> bool:
    if not _META_CAPABILITY_RE.search(clean_msg or ""):
        return False
    # If an explicit action verb targets a known company or $TICKER, honor it instead.
    if re.search(r"\$[A-Za-z]{1,5}\b", clean_msg or ""):
        return False
    if _STOCK_VERB_RE.search(clean_msg or ""):
        low = (clean_msg or "").lower()
        if any(re.search(rf"\b{re.escape(name)}\b", low) for name in COMPANY_TICKERS):
            return False
    return True


def extract_noiro_stock_symbol(clean_msg: str) -> str | None:
    """Extracts ticker symbols from `/stock`, `$TICKER`, or natural stock-analysis requests."""
    msg = (clean_msg or "").strip()
    if not msg or _FLIGHT_GUARD_RE.search(msg) or _is_meta_capability_question(msg):
        return None

    m_slash = re.match(r"^/stock\s+\$?([A-Za-z][A-Za-z0-9.\-]{0,7})\b", msg, re.IGNORECASE)
    if m_slash:
        return m_slash.group(1).upper()

    m_dollar = re.search(r"\$([A-Za-z]{1,5}(?:-[A-Za-z]{1,4})?)\b", msg)
    if m_dollar:
        return m_dollar.group(1).upper()

    if not _STOCK_INTENT_RE.search(msg):
        return None

    low = msg.lower()
    for name, ticker in COMPANY_TICKERS.items():
        if re.search(rf"\b{re.escape(name)}\b", low):
            return ticker

    # Explicit uppercase ticker token (2..5 chars) anywhere in a stock query
    for tok in re.findall(r"\b([A-Z]{2,5}(?:-[A-Z]{2,4})?)\b", msg):
        if tok not in _STOCK_STOPWORDS:
            return tok

    # Command form like "analyze stock analysis for aapl" or "check stock crwd"
    m_cmd = re.match(
        r"^(?:(?:analyze|analyse|check|run|pull|get|show)\s+(?:the\s+)?stock(?:\s+analysis)?(?:\s+for|\s+on)?|stock\s+analysis(?:\s+for|\s+on)?)\s+([A-Za-z][A-Za-z0-9.\-]{0,7})\b",
        msg,
        re.IGNORECASE,
    )
    if m_cmd:
        cand = m_cmd.group(1).strip()
        if cand.upper() not in _STOCK_STOPWORDS:
            return COMPANY_TICKERS.get(cand.lower(), cand.upper())

    return None


def extract_noiro_search_query(clean_msg: str) -> str | None:
    """Extracts search queries from explicit prefixes, link/browser asks, or live-news questions."""
    msg = (clean_msg or "").strip()
    if not msg or _FLIGHT_GUARD_RE.search(msg) or _is_meta_capability_question(msg):
        return None
    if _URL_RE.search(msg):
        return None

    m_exp = _EXPLICIT_SEARCH_RE.match(msg)
    if m_exp:
        q = m_exp.group(1).strip().strip("?.!")
        return q or None

    if wants_direct_link(msg) or wants_browser_open(msg):
        cleaned = clean_link_search_query(msg)
        if cleaned and not _DEICTIC_ONLY_RE.fullmatch(cleaned):
            # Require at least one non-filler token so bare deictics stay unresolved
            meaningful = [
                tok for tok in re.findall(r"[a-z0-9.\-]+", cleaned.lower())
                if tok not in _LINK_FILLER_TOKENS
            ]
            if meaningful:
                return cleaned
        return None

    if _LIVE_NEWS_RE.search(msg):
        q = re.sub(r"^(?:what\s+do\s+you\s+think\s+about\s+|tell\s+me\s+about\s+)", "", msg, flags=re.IGNORECASE)
        q = q.strip().rstrip("?.!")
        return q or msg

    for pat in (_NEWS_ABOUT_RE, _WHAT_HAPPENED_RE):
        m = pat.search(msg)
        if m:
            topic = m.group(1).strip().rstrip("?.!")
            if topic:
                return msg.rstrip("?.!")

    return None


def needs_llm_tool_decision(clean_msg: str) -> bool:
    """Returns True when Step A missed a concrete target, yet Qwen tool calling should inspect the turn."""
    msg = (clean_msg or "").strip()
    if not msg or len(msg) < 6:
        return False
    if _FLIGHT_GUARD_RE.search(msg) or _is_meta_capability_question(msg):
        return False
    return bool(_TOOL_DECISION_HINT_RE.search(msg))


def _extract_recent_subject(history: list[dict[str, str]]) -> str | None:
    """Extracts the most recent stock ticker/company or search topic from tool history digests."""
    for msg in reversed(history[-6:]):
        content = str(msg.get("content") or msg.get("text") or "")
        if not content:
            continue
        m_stock = re.search(r"\[Tool Context \(stock:([A-Z0-9.\-]+)\)\]", content)
        if m_stock:
            sym = m_stock.group(1).strip()
            comp = _TICKER_COMPANY_NAMES.get(sym, "")
            return comp or sym
        m_search = re.search(r"\[Tool Context \(search:([^\)\]]+)\)\]", content)
        if m_search:
            return m_search.group(1).strip()[:60]
    return None


def _is_ambiguous_followup_query(query: str, raw_msg: str) -> bool:
    """Returns True when a search query lacks an explicit entity and should inherit conversation subject."""
    if re.match(r"^/search\b", (raw_msg or "").strip(), re.IGNORECASE):
        tokens = re.findall(r"[A-Za-z0-9.\-]+", query)
        low = query.lower()
        if any(re.search(rf"\b{re.escape(k)}\b", low) for k in COMPANY_TICKERS):
            return False
        if len(tokens) >= 2:
            return False
    low_q = (query or "").lower()
    if any(re.search(rf"\b{re.escape(k)}\b", low_q) for k in COMPANY_TICKERS):
        return False
    words = re.findall(r"\b[A-Za-z][A-Za-z0-9.\-]*\b", (query or "").strip())
    for idx, tok in enumerate(words):
        if tok.isupper() and len(tok) >= 2 and tok not in _STOCK_STOPWORDS:
            return False
        if idx > 0 and tok[0].isupper() and len(tok) >= 3 and tok.upper() not in _STOCK_STOPWORDS:
            return False
    return True


def _enrich_query_with_subject(query: str, subject: str | None) -> str:
    """Prepends recent conversation subject to vague follow-up queries for crisp DDG hits."""
    cleaned = re.sub(
        r"^(?:what\s+(?:are|is)\s+(?:the\s+)?|tell\s+me\s+(?:about\s+)?|give\s+me\s+(?:an?\s+examples?\s+of\s+)?)",
        "",
        (query or "").strip(),
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\b(?:with\s+this|about\s+this|for\s+this|on\s+this|of\s+this)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip("?.!")
    if not cleaned:
        cleaned = (query or "").strip().rstrip("?.!")
    if not subject:
        return cleaned
    low = cleaned.lower()
    subject_tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9.\-]+", subject) if len(tok) >= 3]
    if any(tok in low for tok in subject_tokens):
        return cleaned
    return f"{subject} {cleaned}".strip()


def run_web_search(
    query: str,
    *,
    ddg_search_fn: Callable[..., list[dict[str, Any]]],
    format_ddg_fn: Callable[[str, list[dict[str, Any]]], str],
    scrape_fn: Callable[..., str] | None = None,
    scrape_top: bool = False,
    max_scrapes: int = 2,
    links_out: list[dict[str, str]] | None = None,
) -> str:
    """Runs DuckDuckGo search and optionally enriches snippets with up to `max_scrapes` scraped article excerpts."""
    results = ddg_search_fn(query, max_results=5)
    snippets = format_ddg_fn(query, results) if results else ""
    if not snippets or not results:
        return "No web results returned."

    if links_out is not None:
        extracted = extract_links_from_search_results(results, max_links=5)
        seen_existing = {item.get("url") for item in links_out if item.get("url")}
        for item in extracted:
            if item["url"] not in seen_existing:
                links_out.append(item)
                seen_existing.add(item["url"])

    if scrape_top and scrape_fn and results and max_scrapes > 0:
        seen_urls: set[str] = set()
        excerpts: list[str] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            # Only auto-scrape live results with explicit 'url' key (avoids tripping minimal test stubs).
            top_url = str(item.get("url") or "").strip()
            if not top_url.startswith(("http://", "https://")) or top_url in seen_urls:
                continue
            low_u = top_url.lower()
            if any(ad in low_u for ad in _AD_URL_MARKERS):
                continue
            seen_urls.add(top_url)
            excerpt = scrape_fn(top_url, max_chars=1400, timeout=4.0)
            if excerpt and not excerpt.startswith(("Scrape error", "Scrape blocked")):
                excerpts.append(excerpt)
            if len(excerpts) >= max_scrapes:
                break
        if excerpts:
            snippets = f"{snippets}\n\nScraped Article Excerpts:\n" + "\n\n---\n".join(excerpts)
    return snippets


def _format_stock_payload(clean_msg: str, sym: str, raw_analysis: str) -> str:
    raw = (raw_analysis or "").strip()
    head = raw[:180].lower()
    is_error = ("=== stock analysis" not in head) and any(
        marker in head
        for marker in ("timed out", "offline", "returned an error", "was not found", "unexpected error")
    )
    if is_error:
        return (
            f"User asked about stock {sym}: {clean_msg}\n\n"
            f"Stock analyzer status:\n{raw}\n\n"
            "CRITICAL: The stock analyzer failed or timed out above. State that plainly in 1 short sentence. "
            "Do NOT invent prices, ranges, or financial advice."
        )
    return (
        f"User asked about stock {sym}: {clean_msg}\n\n"
        f"Read-only stock-analyzer output:\n{raw}\n\n"
        "Deliver your sharp, blunt, concise assessment citing ONLY the exact prices, key levels, "
        "and specific news catalysts above. Never emit generic financial-advisor disclaimers."
    )


def build_tool_history_digest(
    clean_msg: str,
    tool_label: str | None,
    enriched_payload: str,
    max_chars: int = 1200,
) -> str:
    """Retains compact factual tool output in conversation history for follow-up questions."""
    base = (clean_msg or "").strip()
    if not tool_label or not enriched_payload:
        return base[:900]

    kept_lines: list[str] = []
    for raw_line in enriched_payload.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith((
            "CRITICAL:",
            "Deliver your sharp",
            "Answer the user directly",
            "NOTICE FOR ORION:",
            "User asked about stock ",
            "Today is ",
        )):
            continue
        if line.startswith("-----------------------------------"):
            break  # Keep summary, levels, verdict, and catalysts in compact history
        kept_lines.append(line)

    digest = "\n".join(kept_lines).strip()
    if not digest:
        return base[:900]
    combined = f"{base}\n[Tool Context ({tool_label})]\n{digest}"
    if len(combined) > max_chars:
        combined = combined[: max_chars - 3].rstrip() + "..."
    return combined


def _format_search_payload(
    query: str,
    snippets: str,
    is_followup: bool = False,
    opened_url: str | None = None,
    direct_link_requested: bool = False,
    desktop_mode: bool = False,
) -> str:
    today_str = datetime.now().strftime("%B %d, %Y")
    if desktop_mode:
        url_rule = "Desktop voice mode: deliver ONLY the concise answer. Do NOT output, print, or read raw URLs (http/https links)."
    else:
        url_rule = "Never invent URLs; cite only verified URLs from the snippets above."
    if is_followup:
        instruction = (
            "Answer ONLY the user's latest follow-up question with concrete details from these NEW live web snippets "
            f"and scraped articles. Do NOT repeat your previous stock-analyzer overview. {url_rule}"
        )
    else:
        instruction = f"Answer the user directly and concisely using these live snippets. {url_rule}"
    if direct_link_requested and not desktop_mode:
        instruction = (
            f"{instruction} Include the top verified URL from the search snippets in your reply "
            "(never altering or inventing URLs)."
        )
    if opened_url:
        if desktop_mode:
            dom = _extract_domain(opened_url) or "the page"
            instruction = (
                f"Opened verified page ({dom}) in the user's browser.\n"
                f"{instruction} Confirm concisely that it is pulled up without printing or reading any raw URL."
            )
        else:
            instruction = (
                f"Verified URL opened in the user's browser: {opened_url}\n"
                f"{instruction} Confirm the exact opened URL concisely."
            )
    if (snippets or "").strip() == "No web results returned.":
        instruction = f"{instruction} Do NOT guess or suggest example URLs."
    return (
        f"Today is {today_str}. Read-only web search query: {query}\n\n"
        f"Search Snippets:\n{snippets}\n\n"
        f"{instruction}"
    )


def _format_scrape_payload(
    clean_msg: str,
    url: str,
    page_text: str,
    opened_url: str | None = None,
    desktop_mode: bool = False,
) -> str:
    today_str = datetime.now().strftime("%B %d, %Y")
    if desktop_mode:
        tail = (
            "Answer the user directly and concisely from this scraped page content. "
            "Desktop voice mode: do NOT output, print, or read raw URLs (http/https links)."
        )
        if opened_url:
            dom = _extract_domain(opened_url) or "the page"
            tail = f"Opened verified page ({dom}) in the user's browser.\n{tail} Confirm concisely."
    else:
        tail = "Answer the user directly and concisely from this scraped page content. Never invent URLs."
        if opened_url:
            tail = f"Verified URL opened in the user's browser: {opened_url}\n{tail} Confirm concisely."
    return (
        f"Today is {today_str}. User request: {clean_msg}\n\n"
        f"Read-only scraped webpage ({url}):\n{page_text}\n\n"
        f"{tail}"
    )


_PLACEHOLDER_DOMAINS = frozenset({"example.com", "example.org", "example.net"})


def _is_grounded_scrape_target(
    target_url: str,
    clean_msg: str,
    recent_links: list[dict[str, str]] | None = None,
) -> bool:
    """Blocks placeholder URLs (example.com) and ungrounded LLM-invented URLs."""
    dom = _extract_domain(target_url)
    if not dom or dom in _PLACEHOLDER_DOMAINS:
        return False
    norm_target = target_url.strip().rstrip("/").lower()
    low_msg = (clean_msg or "").lower()
    if norm_target in low_msg or dom in low_msg:
        return True
    for item in recent_links or []:
        u = str(item.get("url") or "").strip().rstrip("/").lower()
        d = str(item.get("domain") or "").strip().lower()
        if (u and u == norm_target) or (d and d == dom):
            return True
    return False


def _build_scraped_link_item(url: str, page_text: str) -> dict[str, str]:
    domain = _extract_domain(url)
    title = ""
    for line in (page_text or "").splitlines():
        if line.startswith("Title:"):
            title = line.split("Title:", 1)[1].strip()
            break
    return {
        "title": (title or domain or url)[:160],
        "url": url,
        "domain": domain,
        "snippet": "",
    }


def resolve_noiro_tool_context(
    clean_msg: str,
    history: list[dict[str, str]],
    *,
    noiro_client_obj: Any,
    stock_fn: Callable[..., str],
    ddg_search_fn: Callable[..., list[dict[str, Any]]],
    format_ddg_fn: Callable[[str, list[dict[str, Any]]], str],
    scrape_fn: Callable[..., str] = scrape_webpage,
    launch_browser: bool = False,
    scrape_top_search: bool = True,
    on_status: Callable[[str], None] | None = None,
    allow_open_browser: bool = False,
    desktop_mode: bool = False,
    recent_links: list[dict[str, str]] | None = None,
    links_out: list[dict[str, str]] | None = None,
    opened_urls_out: list[str] | None = None,
    open_browser_fn: Callable[[str], tuple[bool, str]] | None = None,
) -> tuple[str, str | None]:
    """Executes deterministic read-only tools first, then optional LLM-planned tool calls."""
    opener = open_browser_fn or open_public_url_in_browser

    def _append_links(items: list[dict[str, str]]) -> None:
        if links_out is None:
            return
        seen = {x.get("url") for x in links_out if x.get("url")}
        for item in items:
            u = item.get("url")
            if u and u not in seen:
                links_out.append(item)
                seen.add(u)

    def _maybe_open_url(target_url: str, *, force: bool = False) -> str | None:
        if not (allow_open_browser and target_url and (force or wants_browser_open(clean_msg))):
            return None
        ok, _info = opener(target_url)
        if ok:
            if opened_urls_out is not None and target_url not in opened_urls_out:
                opened_urls_out.append(target_url)
            return target_url
        return None

    # Step A1: Explicit URL scrape (and optional desktop browser launch)
    scrape_url = extract_noiro_scrape_url(clean_msg)
    if scrape_url:
        if on_status:
            on_status(f"Noiro scraping {scrape_url}...")
        page_text = scrape_fn(scrape_url)
        _append_links([_build_scraped_link_item(scrape_url, page_text)])
        opened_url = _maybe_open_url(scrape_url)
        return (
            _format_scrape_payload(
                clean_msg,
                scrape_url,
                page_text,
                opened_url=opened_url,
                desktop_mode=desktop_mode,
            ),
            f"scrape:{scrape_url}",
        )

    # Step A1b: Follow-up against recent verified links (e.g. "open that link", "pull it up", "open the Reuters link")
    if (
        (wants_browser_open(clean_msg) or wants_direct_link(clean_msg))
        and recent_links
        and not extract_noiro_stock_symbol(clean_msg)
        and not re.match(r"^/search\b", (clean_msg or "").strip(), re.IGNORECASE)
        and not _FLIGHT_GUARD_RE.search(clean_msg)
    ):
        matched = match_recent_link(clean_msg, recent_links)
        if matched and matched.get("url"):
            target_url = matched["url"]
            ordered = [matched] + [r for r in recent_links if r.get("url") != target_url]
            _append_links(ordered)
            opened_url = _maybe_open_url(
                target_url,
                force=bool(desktop_mode and allow_open_browser),
            )
            title_lbl = matched.get("title") or matched.get("domain") or "the page"
            dom_lbl = matched.get("domain") or _extract_domain(target_url) or "web"
            if opened_url:
                if desktop_mode:
                    payload = (
                        f"User request: {clean_msg}\n\n"
                        f"Verified page opened in the user's browser: {title_lbl} ({dom_lbl}).\n\n"
                        "Desktop voice mode: confirm concisely in 1 short sentence that you pulled it up "
                        "without outputting, printing, or reading any raw URL."
                    )
                else:
                    payload = (
                        f"User request: {clean_msg}\n\n"
                        f"Verified URL opened in the user's browser: {opened_url}\n"
                        f"Page title: {title_lbl}\n\n"
                        "Confirm concisely that you opened this exact verified URL in their browser."
                    )
            else:
                if desktop_mode:
                    payload = (
                        f"User request: {clean_msg}\n\n"
                        f"Matched verified page: {title_lbl} ({dom_lbl}). Browser launch was not active or failed.\n\n"
                        "Desktop voice mode: state concisely that the page could not be opened in the browser without reading raw URLs."
                    )
                else:
                    payload = (
                        f"User request: {clean_msg}\n\n"
                        f"Verified direct URL:\nTitle: {title_lbl}\n"
                        f"URL: {target_url}\n\n"
                        "Give this exact verified URL concisely. Never invent or alter the URL."
                    )
            return payload, f"link:{target_url}"

    # Step A2: Stock analyzer
    stock_sym = extract_noiro_stock_symbol(clean_msg)
    if stock_sym:
        if on_status:
            on_status(f"Noiro pulling read-only stock analysis for {stock_sym}...")
        raw_analysis = stock_fn(stock_sym, launch_browser=launch_browser)
        _append_links(_build_stock_links(stock_sym))
        return _format_stock_payload(clean_msg, stock_sym, raw_analysis), f"stock:{stock_sym}"

    # Step A3: Live web search (grounded with recent subject on ambiguous follow-ups)
    subject = _extract_recent_subject(history)
    search_q = extract_noiro_search_query(clean_msg)
    if search_q:
        grounded_q = (
            _enrich_query_with_subject(search_q, subject)
            if (subject and _is_ambiguous_followup_query(search_q, clean_msg))
            else search_q
        )
        is_followup = bool(subject and grounded_q != search_q)
        if on_status:
            on_status(f"Noiro searching live web for {grounded_q}...")
        found_links: list[dict[str, str]] = []
        snippets = run_web_search(
            grounded_q,
            ddg_search_fn=ddg_search_fn,
            format_ddg_fn=format_ddg_fn,
            scrape_fn=scrape_fn,
            scrape_top=scrape_top_search,
            links_out=found_links,
        )
        if is_followup and snippets == "No web results returned." and subject:
            fallback_q = f"{subject} latest news"
            found_links = []
            snippets = run_web_search(
                fallback_q,
                ddg_search_fn=ddg_search_fn,
                format_ddg_fn=format_ddg_fn,
                scrape_fn=scrape_fn,
                scrape_top=scrape_top_search,
                links_out=found_links,
            )
            grounded_q = fallback_q
        _append_links(found_links)
        opened_url = _maybe_open_url(found_links[0]["url"]) if found_links else None
        return (
            _format_search_payload(
                grounded_q,
                snippets,
                is_followup=is_followup,
                opened_url=opened_url,
                direct_link_requested=wants_direct_link(clean_msg),
                desktop_mode=desktop_mode,
            ),
            f"search:{grounded_q}",
        )

    # Step A3b: Follow-up research on recent topic (catalysts, risks, concerns, scandals)
    if (
        subject
        and _FOLLOWUP_WEB_RESEARCH_RE.search(clean_msg)
        and not _is_meta_capability_question(clean_msg)
        and not _FLIGHT_GUARD_RE.search(clean_msg)
    ):
        grounded_q = _enrich_query_with_subject(clean_msg, subject)
        if on_status:
            on_status(f"Noiro searching & scraping web for {grounded_q}...")
        found_links: list[dict[str, str]] = []
        snippets = run_web_search(
            grounded_q,
            ddg_search_fn=ddg_search_fn,
            format_ddg_fn=format_ddg_fn,
            scrape_fn=scrape_fn,
            scrape_top=scrape_top_search,
            links_out=found_links,
        )
        if snippets and snippets != "No web results returned.":
            _append_links(found_links)
            opened_url = _maybe_open_url(found_links[0]["url"]) if found_links else None
            return (
                _format_search_payload(
                    grounded_q,
                    snippets,
                    is_followup=True,
                    opened_url=opened_url,
                    direct_link_requested=wants_direct_link(clean_msg),
                    desktop_mode=desktop_mode,
                ),
                f"search:{grounded_q}",
            )

    # Step B: Native Qwen3.5 tool-calling fallback ONLY when message looks tool-bound
    if not needs_llm_tool_decision(clean_msg) or not hasattr(noiro_client_obj, "plan_tool_calls"):
        return clean_msg, None

    planned = noiro_client_obj.plan_tool_calls(
        history[-6:] + [{"role": "user", "content": clean_msg}],
        NOIRO_TOOL_SCHEMAS,
    )
    if not planned:
        return clean_msg, None

    sections: list[str] = []
    labels: list[str] = []
    planned_links: list[dict[str, str]] = []
    for call in planned[:2]:
        fn_name = str(call.get("name") or "").strip()
        args = call.get("arguments") or {}
        if not isinstance(args, dict):
            continue

        if fn_name == "get_stock_analysis":
            sym = str(args.get("symbol") or "").strip().upper()
            if not sym:
                continue
            sym = COMPANY_TICKERS.get(sym.lower(), sym)
            if on_status:
                on_status(f"Noiro pulling read-only stock analysis for {sym}...")
            raw = stock_fn(sym, launch_browser=launch_browser)
            sections.append(f"[Stock Analysis: {sym}]\n{raw}")
            labels.append(f"stock:{sym}")
            planned_links.extend(_build_stock_links(sym))

        elif fn_name == "web_search":
            q = str(args.get("query") or "").strip()
            if not q:
                continue
            if on_status:
                on_status(f"Noiro searching live web for {q}...")
            snippets = run_web_search(
                q,
                ddg_search_fn=ddg_search_fn,
                format_ddg_fn=format_ddg_fn,
                scrape_fn=scrape_fn,
                scrape_top=scrape_top_search,
                links_out=planned_links,
            )
            sections.append(f"[Web Search: {q}]\n{snippets}")
            labels.append(f"search:{q}")

        elif fn_name == "scrape_webpage":
            target_url = str(args.get("url") or "").strip()
            if not target_url or not _is_grounded_scrape_target(target_url, clean_msg, recent_links):
                continue
            if on_status:
                on_status(f"Noiro scraping {target_url}...")
            page = scrape_fn(target_url)
            sections.append(f"[Scraped Webpage: {target_url}]\n{page}")
            labels.append(f"scrape:{target_url}")
            planned_links.append(_build_scraped_link_item(target_url, page))

    if not sections:
        return clean_msg, None

    _append_links(planned_links)
    opened_url = _maybe_open_url(planned_links[0]["url"]) if planned_links else None
    today_str = datetime.now().strftime("%B %d, %Y")
    joined = "\n\n".join(sections)
    if desktop_mode:
        dom_note = f"\nOpened verified page ({_extract_domain(opened_url)}) in browser.\n" if opened_url else "\n"
        enriched = (
            f"Today is {today_str}. User request: {clean_msg}\n\n"
            f"Live Read-Only Tool Data:\n{joined}\n"
            f"{dom_note}"
            "Answer the user directly and concisely using the live data above. "
            "Desktop voice mode: do NOT output, print, or read raw URLs (http/https links)."
        )
    else:
        opened_note = f"\nVerified URL opened in browser: {opened_url}\n" if opened_url else "\n"
        enriched = (
            f"Today is {today_str}. User request: {clean_msg}\n\n"
            f"Live Read-Only Tool Data:\n{joined}\n"
            f"{opened_note}"
            "Answer the user directly and concisely using the live data above. Never invent URLs."
        )
    return enriched, ", ".join(labels)
