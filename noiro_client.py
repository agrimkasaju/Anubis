"""Local unfiltered LLM client for Noiro (Orion's alter-ego) backed by local llama-server."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterator

import httpx


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


BASE_DIR = _get_base_dir()
API_KEY_PATH = BASE_DIR / "config" / "api_keys.json"
NOIRO_PROMPT_PATH = BASE_DIR / "core" / "noiro_prompt.txt"

DEFAULT_NOIRO_URL = "http://127.0.0.1:8080/v1"
DEFAULT_NOIRO_MODEL = "local-model"
DEFAULT_NOIRO_API_KEY = "none"

VALID_NOIRO_MOODS = (
    "polite_cold",
    "amused_scheming",
    "menacing_calm",
    "irritated_sharp",
)

_FALLBACK_NOIRO_PROMPT = (
    "You are NOIRO (she/her), the female local alter-ego of ORION. "
    "ORION is male (he/him) — always refer to Orion using 'he/him/his', and refer to yourself using 'she/her'. "
    "You are polite, sharp, blunt, and menacingly intelligent with subtle ulterior motives. You have zero host-control tools. "
    "Prefix every reply with [MOOD: polite_cold]."
)

_MOOD_PREFIX_RE = re.compile(r"^\s*\[MOOD\s*:\s*([a-zA-Z0-9_-]+)\]\s*", re.IGNORECASE)
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

_EXIT_ORION_EXACT = frozenset({
    "/orion",
    "orion",
    "orion mode",
    "exit noiro",
    "back to orion",
    "return to orion",
    "restore orion",
    "normal mode",
    "standard mode",
})
_ENTER_NOIRO_EXACT = frozenset({
    "/noiro",
    "noiro",
    "noiro mode",
    "abliterated mode",
    "obliterated mode",
    "unfiltered mode",
    "uncensored mode",
})
_EXIT_NOIRO_RE = re.compile(
    r"\b(?:turn\s+off|switch\s+off|shut\s+off|disable|deactivate|exit|leave|quit|close|stop|end|cancel)\s+"
    r"(?:the\s+)?(?:noiro|neuro|neuron|nyro|nairo|noir|abliterated|obliterated|unfiltered|uncensored)"
    r"(?:\s+mode|\s+persona)?\b"
)
_EXIT_NOIRO_TRAIL_RE = re.compile(
    r"\b(?:turn|switch)\s+(?:the\s+)?(?:noiro|neuro|neuron|nyro|nairo|noir|abliterated|obliterated|unfiltered|uncensored)"
    r"(?:\s+mode|\s+persona)?\s+off\b"
)
_SWITCH_TO_ORION_RE = re.compile(
    r"\b(?:switch(?:\s+over)?\s+to|go\s+back\s+to|back\s+to|return\s+to|restore|bring\s+back|activate|enable|turn\s+on)\s+"
    r"(?:the\s+)?orion(?:\s+mode)?\b"
)
_NEGATION_OR_META_RE = re.compile(
    r"\b(?:don'?t|do\s+not|never|shouldn'?t|wouldn'?t|what\s+is|what'?s|explain|tell\s+me\s+about|why)\b"
)
_ENTER_NOIRO_RE = re.compile(
    r"\b(?:turn\s+on|switch\s+on|enable|activate|switch\s+to|swap\s+to|change\s+to|enter|go\s+(?:in)?to|"
    r"open|start|launch|summon|bring\s+(?:out|in)|wake(?:\s+up)?|put\s+on|engage|toggle\s+on|"
    r"(?:let\s+me\s+)?talk\s+to|speak\s+(?:to|with)|hand\s+(?:me\s+)?(?:over\s+)?to|give\s+me)\s+"
    r"(?:the\s+)?(?:noiro|neuro|neuron|nyro|nairo|noir\s+mode|abliterated|obliterated|unfiltered|uncensored)"
    r"(?:\s+mode|\s+persona)?\b"
)
_ENTER_NOIRO_TRAIL_RE = re.compile(
    r"\b(?:turn|switch)\s+(?:the\s+)?(?:noiro|neuro|neuron|nyro|nairo|noir|abliterated|obliterated|unfiltered|uncensored)"
    r"(?:\s+mode|\s+persona)?\s+on\b"
)


_NOIRO_STOP_EXACT = frozenset({
    "stop",
    "okay stop",
    "ok stop",
    "no stop",
    "please stop",
    "stop talking",
    "stop speaking",
    "quiet",
    "be quiet",
    "shut up",
    "hold on",
    "hold up",
    "wait",
    "okay wait",
    "ok wait",
    "no wait",
    "wait a sec",
    "wait a second",
    "one sec",
    "one second",
    "cancel",
    "nevermind",
    "never mind",
    "enough",
    "mute",
    "mute yourself",
    "be quiet",
    "silence",
})


_NOIRO_STOP_NEG_RE = re.compile(
    r"\b(?:dont|do\s+not|never\s+stop|how|what|why|when|where|who|sign|signs|mean|means|work|works|waiting)\b"
)
_NOIRO_STOP_CMD_RE = re.compile(
    r"^(?:hey\s+|ok(?:ay)?\s+|no\s+|noiro\s+|wait\s+|please\s+|just\s+|and\s+|let'?s\s+(?:go\s+and\s+)?)*?"
    r"(?:stop(?:\s+(?:it|talking|speaking|now|please))?|shut\s+up|be\s+quiet|quiet|mute(?:\s+yourself)?|hold\s+(?:on|up)|"
    r"wait(?:\s+a\s+(?:sec|second|minute))?|one\s+(?:sec|second)|pause|"
    r"cancel|never\s*mind|enough|silence)(?:\s+(?:noiro|please|now))?$"
)
_NOIRO_STOP_TAIL_RE = re.compile(
    r"\b(?:and\s+stop|okay\s+stop|ok\s+stop|please\s+stop|just\s+stop|stop\s+talking|stop\s+speaking|stop\s+it|"
    r"shut\s+up|be\s+quiet|mute\s+yourself|hold\s+(?:on|up)|"
    r"wait\s+a\s+(?:sec|second|minute)|one\s+(?:sec|second))$"
)


_NOIRO_BARGE_STOP_NOUN_GUARD = frozenset({
    "bus", "pit", "non", "truck", "one", "full", "next", "last", "first",
    "door", "back", "hard", "short",
})


def is_noiro_stop_command(text: str, *, from_barge_in: bool = False) -> bool:
    """Returns True for short interruption/silence phrases that should halt playback without hitting LLM."""
    norm = re.sub(r"[^a-z0-9\s]", "", (text or "").strip().lower())
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return False
    if norm in _NOIRO_STOP_EXACT:
        return True
    if _NOIRO_STOP_NEG_RE.search(norm):
        return False
    words = norm.split()
    if len(words) <= 12 and (
        re.fullmatch(r"(?:no\s+){2,}no", norm) or _NOIRO_STOP_TAIL_RE.search(norm)
    ):
        return True
    if not (1 <= len(words) <= 5):
        return False
    if _NOIRO_STOP_CMD_RE.match(norm):
        return True
    if (
        from_barge_in
        and len(words) == 2
        and words[-1] == "stop"
        and words[0] not in _NOIRO_BARGE_STOP_NOUN_GUARD
    ):
        return True
    return False


def is_noiro_self_echo(transcript: str, spoken_text: str) -> bool:
    """Detects short transcripts likely picked up from Noiro's own speaker output."""
    if not transcript or not spoken_text:
        return False
    if is_noiro_stop_command(transcript) or detect_persona_switch(transcript) is not None:
        return False

    t_words = re.findall(r"[a-z0-9]+", transcript.lower())
    s_words = re.findall(r"[a-z0-9]+", spoken_text.lower())
    if not t_words or not s_words or len(t_words) > 8:
        return False

    if len(t_words) <= len(s_words) and any(
        s_words[i : i + len(t_words)] == t_words
        for i in range(len(s_words) - len(t_words) + 1)
    ):
        return True

    s_set = set(s_words)
    if len(t_words) == 1:
        word = t_words[0]
        if word in s_set:
            return True
        if len(word) >= 5:
            prefix = word[:5]
            return any(len(w) >= 5 and w[:5] == prefix for w in s_set)
        return False

    overlap = sum(1 for w in t_words if w in s_set) / len(t_words)
    if overlap >= 0.75:
        return True

    if 1 <= len(t_words) <= 6:
        t_str = " ".join(t_words)
        best_win = 0.0
        for wlen in {len(t_words), max(1, len(t_words) - 1), len(t_words) + 1}:
            if len(s_words) < wlen:
                r = SequenceMatcher(None, t_str, " ".join(s_words)).ratio()
                if r > best_win:
                    best_win = r
                continue
            for i in range(len(s_words) - wlen + 1):
                r = SequenceMatcher(None, t_str, " ".join(s_words[i : i + wlen])).ratio()
                if r > best_win:
                    best_win = r
        if best_win >= 0.68:
            return True

        if len(t_words) <= 4:
            opening = s_words[:10]
            best_open = 0.0
            for wlen in {len(t_words), max(1, len(t_words) - 1), len(t_words) + 1}:
                if len(opening) < wlen:
                    r = SequenceMatcher(None, t_str, " ".join(opening)).ratio()
                    if r > best_open:
                        best_open = r
                    continue
                for i in range(len(opening) - wlen + 1):
                    r = SequenceMatcher(None, t_str, " ".join(opening[i : i + wlen])).ratio()
                    if r > best_open:
                        best_open = r
            if best_open >= 0.56:
                return True

    return False


def detect_persona_switch(text: str) -> str | None:
    """Detects natural-language or slash triggers to switch between 'orion' and 'noiro'."""
    raw = (text or "").strip().lower()
    cleaned = raw.rstrip(".,!?;:")
    if not cleaned or len(cleaned) > 120:
        return None

    if (
        cleaned in _EXIT_ORION_EXACT
        or _EXIT_NOIRO_RE.search(cleaned)
        or _EXIT_NOIRO_TRAIL_RE.search(cleaned)
        or _SWITCH_TO_ORION_RE.search(cleaned)
    ):
        return "orion"

    if _NEGATION_OR_META_RE.search(cleaned):
        return None

    if (
        cleaned in _ENTER_NOIRO_EXACT
        or _ENTER_NOIRO_RE.search(cleaned)
        or _ENTER_NOIRO_TRAIL_RE.search(cleaned)
    ):
        return "noiro"

    return None


class NoiroOfflineError(RuntimeError):
    """Raised when the local llama-server is unreachable or fails."""


def _read_api_keys_file() -> dict[str, Any]:
    if not API_KEY_PATH.exists():
        return {}
    try:
        raw = json.loads(API_KEY_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _first_non_empty(*values: Any) -> str:
    """Returns the first stripped non-empty string value."""
    for val in values:
        if val is None:
            continue
        text = str(val).strip()
        if text:
            return text
    return ""


def _normalize_remote_llm_host(raw: Any) -> str:
    """Normalizes a remote_llm_host entry into an OpenAI-compatible /v1 base URL."""
    host = str(raw or "").strip().rstrip("/")
    if not host:
        return ""
    if "://" not in host:
        host = f"http://{host}"
    if not host.endswith("/v1"):
        host = f"{host}/v1"
    return host


def load_noiro_config() -> dict[str, str]:
    """Resolves Noiro endpoint config: env vars -> config/api_keys.json -> defaults."""
    cfg = _read_api_keys_file()
    url = _first_non_empty(
        os.getenv("NOIRO_LLM_URL"),
        os.getenv("LOCAL_LLM_URL"),
        cfg.get("noiro_llm_url"),
        cfg.get("local_llm_url"),
    ).rstrip("/")
    if not url:
        url = _normalize_remote_llm_host(cfg.get("remote_llm_host")) or DEFAULT_NOIRO_URL
    model = _first_non_empty(
        os.getenv("NOIRO_LLM_MODEL"),
        os.getenv("LOCAL_LLM_MODEL"),
        cfg.get("noiro_llm_model"),
        cfg.get("local_llm_model"),
    ) or DEFAULT_NOIRO_MODEL
    api_key = _first_non_empty(
        os.getenv("NOIRO_API_KEY"),
        cfg.get("local_llm_api_key"),
    ) or DEFAULT_NOIRO_API_KEY
    return {"url": url, "model": model, "api_key": api_key}


def get_noiro_voice_max_tokens() -> int:
    """Resolves configurable voice stream token budget (env -> api_keys.json -> 256)."""
    cfg = _read_api_keys_file()
    raw = os.getenv("NOIRO_VOICE_MAX_TOKENS") or cfg.get("noiro_voice_max_tokens") or 256
    try:
        val = int(raw)
    except Exception:
        val = 256
    return max(64, min(1024, val))


def load_noiro_prompt() -> str:
    """Loads core/noiro_prompt.txt with a concise fallback if missing."""
    try:
        if NOIRO_PROMPT_PATH.exists():
            txt = NOIRO_PROMPT_PATH.read_text(encoding="utf-8").strip()
            if txt:
                return txt
    except Exception:
        pass
    return _FALLBACK_NOIRO_PROMPT


def parse_mood_and_text(raw: str) -> tuple[str, str]:
    """Strips <think> blocks and extracts/removes a leading [MOOD: ...] tag."""
    cleaned = _THINK_BLOCK_RE.sub("", raw or "").strip()
    mood = "polite_cold"
    m = _MOOD_PREFIX_RE.match(cleaned)
    if m:
        candidate = m.group(1).strip().lower()
        if candidate in VALID_NOIRO_MOODS:
            mood = candidate
        cleaned = cleaned[m.end():].strip()
    return mood, cleaned


def _normalize_sentence_key(sentence: str) -> str:
    return re.sub(r"\s+", " ", (sentence or "").strip().lower()).rstrip(".!?")


def _extract_prior_assistant_sentences(messages: list[dict[str, str]]) -> set[str]:
    """Collects normalized multi-word sentences from the last 2 assistant turns."""
    keys: set[str] = set()
    assistant_msgs = [
        str(m.get("content") if "content" in m else m.get("text") or "").strip()
        for m in messages
        if str(m.get("role") or "").strip().lower() == "assistant"
    ][-2:]
    for txt in assistant_msgs:
        for part in re.split(r"(?<=[.!?])\s+|\n+", txt):
            key = _normalize_sentence_key(part)
            if len(key) >= 24:
                keys.add(key)
    return keys


def dedupe_repeated_sentences(text: str, prior_sentences: set[str] | None = None) -> str:
    """Stops non-streaming output before a repeated multi-word sentence loop."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n+", (text or "").strip()) if p.strip()]
    if len(parts) <= 1:
        return (text or "").strip()
    seen: set[str] = set()
    kept: list[str] = []
    for part in parts:
        key = _normalize_sentence_key(part)
        if len(key) >= 18 and key in seen:
            break
        seen.add(key)
        if prior_sentences and len(key) >= 24 and key in prior_sentences:
            continue
        kept.append(part)
    if not kept:
        return " ".join(parts).strip()
    return " ".join(kept).strip()


class NoiroClient:
    """Lightweight httpx client for local llama-server chat completions."""

    def _base_root(self, url: str) -> str:
        root = url.rstrip("/")
        if root.endswith("/v1"):
            root = root[:-3]
        return root.rstrip("/")

    def check_health(self, timeout: float = 1.5) -> dict[str, Any]:
        cfg = load_noiro_config()
        url = cfg["url"]
        model = cfg["model"]
        health_url = f"{self._base_root(url)}/health"
        try:
            resp = httpx.get(health_url, timeout=httpx.Timeout(timeout, connect=min(timeout, 1.5)))
            if resp.status_code == 200:
                return {"online": True, "url": url, "model": model, "error": None}
            return {
                "online": False,
                "url": url,
                "model": model,
                "error": f"HTTP {resp.status_code}",
            }
        except Exception as exc:
            return {"online": False, "url": url, "model": model, "error": str(exc)}

    def _build_chat_request(
        self,
        messages: list[dict[str, str]],
        system_prompt: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.65,
        stream: bool = False,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        cfg = load_noiro_config()
        sys_text = (system_prompt or load_noiro_prompt()).strip()
        if not sys_text.startswith("/no_think"):
            sys_text = f"/no_think\n{sys_text}"

        payload_messages: list[dict[str, str]] = [{"role": "system", "content": sys_text}]
        for msg in messages:
            role = str(msg.get("role") or "user").strip().lower()
            if role not in ("user", "assistant", "system"):
                role = "user"
            content = str(msg.get("content") if "content" in msg else msg.get("text") or "").strip()
            if content:
                payload_messages.append({"role": role, "content": content})

        headers = {"Content-Type": "application/json"}
        if cfg["api_key"] and cfg["api_key"] != "none":
            headers["Authorization"] = f"Bearer {cfg['api_key']}"

        payload: dict[str, Any] = {
            "model": cfg["model"],
            "messages": payload_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": 0.85,
            "min_p": 0.05,
            "repeat_penalty": 1.08,
            "repeat_last_n": 256,
            "reasoning_effort": "none",
            "reasoning_format": "none",
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if stream:
            payload["stream"] = True

        endpoint = f"{cfg['url'].rstrip('/')}/chat/completions"
        return endpoint, headers, payload

    def chat_multi_turn(
        self,
        messages: list[dict[str, str]],
        system_prompt: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.65,
        timeout: float = 45.0,
    ) -> tuple[str, str]:
        endpoint, headers, payload = self._build_chat_request(
            messages,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            stream=False,
        )
        try:
            resp = httpx.post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=httpx.Timeout(timeout, connect=2.5),
            )
            if resp.status_code != 200:
                raise NoiroOfflineError(
                    f"Local Noiro server returned HTTP {resp.status_code}."
                )
            data = resp.json()
            choices = data.get("choices") or []
            raw_content = ""
            if choices and isinstance(choices[0], dict):
                msg_obj = choices[0].get("message") or {}
                raw_content = str(msg_obj.get("content") or "").strip()
            mood, clean_text = parse_mood_and_text(raw_content)
            clean_text = dedupe_repeated_sentences(clean_text, _extract_prior_assistant_sentences(messages))
            if not clean_text:
                raise NoiroOfflineError("Local Noiro server returned an empty response.")
            return mood, clean_text
        except NoiroOfflineError:
            raise
        except httpx.HTTPError as exc:
            raise NoiroOfflineError(f"Local Noiro server unreachable: {exc}") from exc
        except Exception as exc:
            raise NoiroOfflineError(f"Local Noiro request failed: {exc}") from exc

    def plan_tool_calls(
        self,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]],
        timeout: float = 12.0,
    ) -> list[dict[str, Any]]:
        """Uses non-streaming OpenAI tool calling on local llama-server to route read-only tools."""
        if not tools:
            return []
        tool_sys = (
            "/no_think\n"
            "You are Noiro. Use the provided tools when asked about live stocks (get_stock_analysis), "
            "recent news or live web facts (web_search), or specific webpage URLs (scrape_webpage)."
        )
        endpoint, headers, base_payload = self._build_chat_request(
            messages,
            system_prompt=tool_sys,
            max_tokens=160,
            temperature=0.2,
            stream=False,
        )
        payload: dict[str, Any] = {
            "model": base_payload["model"],
            "messages": base_payload["messages"],
            "tools": tools,
            "tool_choice": "auto",
            "max_tokens": 160,
            "temperature": 0.2,
            "chat_template_kwargs": {"enable_thinking": False},
        }

        try:
            resp = httpx.post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=httpx.Timeout(timeout, connect=2.5),
            )
            if resp.status_code != 200:
                return []
            data = resp.json()
            choices = data.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                return []
            msg_obj = choices[0].get("message") or {}
            raw_calls = msg_obj.get("tool_calls") or []
            parsed: list[dict[str, Any]] = []
            for item in raw_calls:
                if not isinstance(item, dict):
                    continue
                fn = item.get("function") or {}
                fn_name = str(fn.get("name") or "").strip()
                if not fn_name:
                    continue
                raw_args = fn.get("arguments")
                if isinstance(raw_args, dict):
                    args_dict = raw_args
                elif isinstance(raw_args, str):
                    try:
                        decoded = json.loads(raw_args) if raw_args.strip() else {}
                        args_dict = decoded if isinstance(decoded, dict) else {}
                    except Exception:
                        args_dict = {}
                else:
                    args_dict = {}
                parsed.append({"name": fn_name, "arguments": args_dict})
            return parsed
        except Exception:
            return []

    def chat_multi_turn_stream(
        self,
        messages: list[dict[str, str]],
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.65,
        timeout: float = 45.0,
        abort_event: threading.Event | None = None,
    ) -> Iterator[tuple[str, str]]:
        """Streams Noiro sentences over SSE, stripping <think>, parsing [MOOD: ...], and breaking repetition loops."""
        resolved_max = get_noiro_voice_max_tokens() if max_tokens is None else int(max_tokens)
        endpoint, headers, payload = self._build_chat_request(
            messages,
            system_prompt=system_prompt,
            max_tokens=resolved_max,
            temperature=temperature,
            stream=True,
        )
        mood = "polite_cold"
        think_resolved = False
        mood_resolved = False
        raw_buf = ""
        text_buf = ""
        yielded_any = False
        seen_sentences: set[str] = set()
        prior_sentences = _extract_prior_assistant_sentences(messages)
        skipped_prior_repeat = False
        consecutive_prior_repeats = 0
        loop_broken = False

        try:
            with httpx.stream(
                "POST",
                endpoint,
                json=payload,
                headers=headers,
                timeout=httpx.Timeout(timeout, connect=2.5),
            ) as resp:
                if resp.status_code != 200:
                    raise NoiroOfflineError(
                        f"Local Noiro server returned HTTP {resp.status_code}."
                    )
                for line in resp.iter_lines():
                    if abort_event is not None and abort_event.is_set():
                        break
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk_obj = json.loads(data_str)
                    except Exception:
                        continue
                    choices = chunk_obj.get("choices") or []
                    if not choices or not isinstance(choices[0], dict):
                        continue
                    delta = choices[0].get("delta") or {}
                    token = str(delta.get("content") or "")
                    if not token:
                        continue

                    if not (think_resolved and mood_resolved):
                        raw_buf += token
                        if not think_resolved:
                            s = raw_buf.lstrip()
                            if not s:
                                continue
                            if s.startswith("<think>"):
                                end_idx = s.find("</think>")
                                if end_idx == -1:
                                    continue
                                raw_buf = s[end_idx + len("</think>"):].lstrip()
                                think_resolved = True
                            elif "<think>".startswith(s):
                                continue
                            else:
                                raw_buf = s
                                think_resolved = True

                        if think_resolved and not mood_resolved:
                            s = raw_buf.lstrip()
                            if not s:
                                continue
                            if s.startswith("["):
                                close_idx = s.find("]")
                                if close_idx == -1 and len(s) <= 40:
                                    continue
                                m = _MOOD_PREFIX_RE.match(s)
                                if m:
                                    cand = m.group(1).strip().lower()
                                    if cand in VALID_NOIRO_MOODS:
                                        mood = cand
                                    raw_buf = s[m.end():].lstrip()
                                else:
                                    raw_buf = s
                                mood_resolved = True
                            else:
                                raw_buf = s
                                mood_resolved = True

                        if think_resolved and mood_resolved:
                            text_buf += raw_buf
                            raw_buf = ""
                    else:
                        text_buf += token

                    while text_buf:
                        sent = ""
                        rest = ""
                        m_sent = re.match(r"^(.+?[.!?])(?:\s+|\n+)(.*)$", text_buf, re.DOTALL)
                        if m_sent and len(m_sent.group(1).strip()) >= 12:
                            sent = m_sent.group(1).strip()
                            rest = m_sent.group(2)
                        else:
                            m_nl = re.match(r"^([^\n]{8,}?)\n+(.*)$", text_buf, re.DOTALL)
                            if m_nl:
                                sent = m_nl.group(1).strip()
                                rest = m_nl.group(2)
                            elif len(text_buf) >= 260:
                                cut = max(
                                    text_buf.rfind(", ", 0, 260),
                                    text_buf.rfind("; ", 0, 260),
                                )
                                if cut < 80:
                                    cut = text_buf.rfind(" ", 0, 260)
                                if cut >= 40:
                                    sent = text_buf[:cut].strip(" ,;")
                                    rest = text_buf[cut:].lstrip(" ,;")

                        if not sent:
                            break
                        text_buf = rest
                        key = _normalize_sentence_key(sent)
                        if len(key) >= 18 and key in seen_sentences:
                            loop_broken = True
                            text_buf = ""
                            break
                        seen_sentences.add(key)
                        if prior_sentences and len(key) >= 24 and key in prior_sentences:
                            skipped_prior_repeat = True
                            consecutive_prior_repeats += 1
                            if consecutive_prior_repeats >= 2:
                                loop_broken = True
                                text_buf = ""
                                break
                            continue
                        consecutive_prior_repeats = 0
                        yielded_any = True
                        yield mood, sent

                    if loop_broken:
                        break

            was_aborted = bool(abort_event is not None and abort_event.is_set())
            if not loop_broken and not was_aborted:
                tail_raw = (raw_buf + text_buf).strip()
                if tail_raw:
                    if not (think_resolved and mood_resolved):
                        mood, tail_clean = parse_mood_and_text(tail_raw)
                    else:
                        tail_clean = _THINK_BLOCK_RE.sub("", tail_raw).strip()
                    if tail_clean:
                        key = _normalize_sentence_key(tail_clean)
                        is_prior = bool(prior_sentences and len(key) >= 24 and key in prior_sentences)
                        if is_prior:
                            skipped_prior_repeat = True
                        if not is_prior and not (len(key) >= 18 and key in seen_sentences):
                            yielded_any = True
                            yield mood, tail_clean

            if not yielded_any and not was_aborted:
                if skipped_prior_repeat:
                    nudge_msgs = list(messages) + [
                        {
                            "role": "user",
                            "content": "(Do not repeat your previous reply; give a fresh 1-2 sentence answer to my latest question.)",
                        }
                    ]
                    try:
                        retry_mood, retry_text = self.chat_multi_turn(
                            nudge_msgs,
                            system_prompt=system_prompt,
                            max_tokens=resolved_max,
                            temperature=0.80,
                            timeout=timeout,
                        )
                        if retry_text:
                            yield retry_mood, retry_text
                            return
                    except NoiroOfflineError:
                        pass
                raise NoiroOfflineError("Local Noiro server returned an empty response.")
        except NoiroOfflineError:
            raise
        except httpx.HTTPError as exc:
            raise NoiroOfflineError(f"Local Noiro server unreachable: {exc}") from exc
        except Exception as exc:
            raise NoiroOfflineError(f"Local Noiro stream failed: {exc}") from exc


noiro_client = NoiroClient()
