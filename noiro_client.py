"""Local unfiltered LLM client for Noiro (Orion's alter-ego) backed by <LOCAL_HOST> llama-server."""

from __future__ import annotations

import json
import os
import re
import sys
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

DEFAULT_NOIRO_URL = "http://<TAILSCALE_IP>:8080/v1"
DEFAULT_NOIRO_MODEL = "models/qwen_options_abliterated-Q4_K_M-imat.gguf"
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
    r"\b(?:switch\s+to|go\s+back\s+to|back\s+to|return\s+to|restore|bring\s+back|activate|enable|turn\s+on)\s+"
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
    """Raised when the local <LOCAL_HOST> llama-server is unreachable or fails."""


def _read_api_keys_file() -> dict[str, Any]:
    if not API_KEY_PATH.exists():
        return {}
    try:
        raw = json.loads(API_KEY_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def load_noiro_config() -> dict[str, str]:
    """Resolves Noiro endpoint config: env vars -> config/api_keys.json -> defaults."""
    cfg = _read_api_keys_file()
    url = str(
        os.getenv("NOIRO_LLM_URL")
        or cfg.get("local_llm_url")
        or DEFAULT_NOIRO_URL
    ).strip().rstrip("/")
    model = str(
        os.getenv("NOIRO_LLM_MODEL")
        or cfg.get("local_llm_model")
        or DEFAULT_NOIRO_MODEL
    ).strip()
    api_key = str(
        os.getenv("NOIRO_API_KEY")
        or cfg.get("local_llm_api_key")
        or DEFAULT_NOIRO_API_KEY
    ).strip() or DEFAULT_NOIRO_API_KEY
    return {"url": url, "model": model, "api_key": api_key}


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


def dedupe_repeated_sentences(text: str) -> str:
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
        kept.append(part)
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
        temperature: float = 0.7,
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
            "top_p": 0.9,
            "min_p": 0.05,
            "repeat_penalty": 1.15,
            "repeat_last_n": 128,
            "presence_penalty": 0.5,
            "frequency_penalty": 0.25,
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
        temperature: float = 0.7,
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
            clean_text = dedupe_repeated_sentences(clean_text)
            if not clean_text:
                raise NoiroOfflineError("Local Noiro server returned an empty response.")
            return mood, clean_text
        except NoiroOfflineError:
            raise
        except httpx.HTTPError as exc:
            raise NoiroOfflineError(f"Local Noiro server unreachable: {exc}") from exc
        except Exception as exc:
            raise NoiroOfflineError(f"Local Noiro request failed: {exc}") from exc

    def chat_multi_turn_stream(
        self,
        messages: list[dict[str, str]],
        system_prompt: str | None = None,
        max_tokens: int = 256,
        temperature: float = 0.7,
        timeout: float = 45.0,
    ) -> Iterator[tuple[str, str]]:
        """Streams Noiro sentences over SSE, stripping <think>, parsing [MOOD: ...], and breaking repetition loops."""
        endpoint, headers, payload = self._build_chat_request(
            messages,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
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

                        if not sent:
                            break
                        text_buf = rest
                        key = _normalize_sentence_key(sent)
                        if len(key) >= 18 and key in seen_sentences:
                            loop_broken = True
                            text_buf = ""
                            break
                        seen_sentences.add(key)
                        yielded_any = True
                        yield mood, sent

                    if loop_broken:
                        break

            if not loop_broken:
                tail_raw = (raw_buf + text_buf).strip()
                if tail_raw:
                    if not (think_resolved and mood_resolved):
                        mood, tail_clean = parse_mood_and_text(tail_raw)
                    else:
                        tail_clean = _THINK_BLOCK_RE.sub("", tail_raw).strip()
                    if tail_clean:
                        key = _normalize_sentence_key(tail_clean)
                        if not (len(key) >= 18 and key in seen_sentences):
                            yielded_any = True
                            yield mood, tail_clean

            if not yielded_any:
                raise NoiroOfflineError("Local Noiro server returned an empty response.")
        except NoiroOfflineError:
            raise
        except httpx.HTTPError as exc:
            raise NoiroOfflineError(f"Local Noiro server unreachable: {exc}") from exc
        except Exception as exc:
            raise NoiroOfflineError(f"Local Noiro stream failed: {exc}") from exc


noiro_client = NoiroClient()
