import json
import os
import sys
from pathlib import Path


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR    = get_base_dir()
CONFIG_DIR  = BASE_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "api_keys.json"


def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)


def config_exists() -> bool:
    return CONFIG_FILE.exists()


def save_api_keys(gemini_api_key: str) -> None:
    ensure_config_dir()

    data: dict = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}

    data["gemini_api_key"] = gemini_api_key.strip()

    CONFIG_FILE.write_text(
        json.dumps(data, indent=2),
        encoding="utf-8"
    )


def load_api_keys() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"❌ Failed to load api_keys.json: {e}")
        return {}


def get_gemini_key() -> str | None:
    return load_api_keys().get("gemini_api_key")


def is_configured() -> bool:
    key = get_gemini_key()
    return bool(key and len(key) > 15)


def _parse_int_env(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return val if val >= minimum else default


def get_serpapi_key() -> str | None:
    env_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if env_key:
        return env_key
    keys = load_api_keys()
    if not isinstance(keys, dict):
        return None
    file_key = str(keys.get("serpapi_api_key") or "").strip()
    return file_key or None


def get_serpapi_settings() -> dict:
    return {
        "monthly_limit": _parse_int_env("SERPAPI_MONTHLY_LIMIT", 250, minimum=1),
        "poll_budget_limit": _parse_int_env("SERPAPI_POLL_BUDGET_LIMIT", 150, minimum=0),
        "allow_playwright_fallback": (
            os.environ.get("FLIGHT_ALLOW_PLAYWRIGHT_FALLBACK", "0").strip() == "1"
        ),
    }