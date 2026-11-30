import json
import os
from pathlib import Path

_CONFIG_PATH = Path(__file__).parent / "api_keys.json"
_ENV_PATH = Path(__file__).parent.parent / ".env"

if _ENV_PATH.exists():
    try:
        for _line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip("'\""))
    except Exception:
        pass

DEFAULT_GEMINI_MODEL          = "gemini-3.5-flash"
DEFAULT_GEMINI_LITE_MODEL     = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_THINKING_LEVEL = "low"
DEFAULT_GEMINI_FALLBACK_MODELS = (
    "gemini-3.5-flash",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
)

# Use a dedicated Live API endpoint for bidiGenerateContent:
DEFAULT_GEMINI_LIVE_MODEL = "gemini-3.8-live"

def get_config() -> dict:
    if _CONFIG_PATH.exists():
        try:
            with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def get_os() -> str:
    """Returns: 'windows' | 'mac' | 'linux'"""
    return get_config().get("os_system", "windows").lower()

def is_windows() -> bool: return get_os() == "windows"
def is_mac()     -> bool: return get_os() == "mac"
def is_linux()   -> bool: return get_os() == "linux"


def get_gemini_model(default: str | None = None) -> str:
    return os.getenv("GEMINI_MODEL") or get_config().get("gemini_model") or default or DEFAULT_GEMINI_MODEL


def get_gemini_lite_model(default: str | None = None) -> str:
    return os.getenv("GEMINI_LITE_MODEL") or get_config().get("gemini_lite_model") or default or DEFAULT_GEMINI_LITE_MODEL


def get_gemini_fallback_models() -> list[str]:
    """Return ordered, deduplicated Gemini models for fallback retries."""
    candidates = [
        get_gemini_model(),
        *DEFAULT_GEMINI_FALLBACK_MODELS,
        get_gemini_lite_model(),
    ]
    return list(dict.fromkeys(m for m in candidates if m))


def get_gemini_live_model(default: str | None = None) -> str:
    return os.getenv("GEMINI_LIVE_MODEL") or get_config().get("gemini_live_model") or default or DEFAULT_GEMINI_LIVE_MODEL


def get_gemini_thinking_level(default: str | None = None) -> str:
    return os.getenv("GEMINI_THINKING_LEVEL") or get_config().get("gemini_thinking_level") or default or DEFAULT_GEMINI_THINKING_LEVEL


def get_gemini_config(**kwargs):
    from google.genai import types
    cfg_kwargs = dict(kwargs)
    thinking_level = get_gemini_thinking_level()
    if thinking_level:
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
    return types.GenerateContentConfig(**cfg_kwargs)


DEFAULT_ORION_VOICE = "Orion"


def get_orion_voice(default: str | None = None) -> str:
    return os.getenv("ORION_VOICE") or get_config().get("orion_voice") or default or DEFAULT_ORION_VOICE