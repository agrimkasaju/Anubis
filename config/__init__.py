import json
import os
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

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
DEFAULT_GEMINI_LIVE_MODEL = "gemini-4-live"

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


DEFAULT_ORION_VOICE = "Fenrir"
SUPPORTED_ORION_VOICES = ("Fenrir", "Charon", "Puck", "Orion", "Orus", "Aoede", "Kore")
DEFAULT_ORION_LIVE_TEMPERATURE = 0.9
DEFAULT_ORION_AFFECTIVE_DIALOG = False

_VOICE_PREFS_PATH = Path(__file__).parent.parent / "data" / "orion_voice_prefs.json"

ACCENT_LOCALE_MAP: dict[str, tuple[str, str]] = {
    "british": ("en-GB", "Dry British wit and crisp RP cadence"),
    "uk": ("en-GB", "Dry British wit and crisp RP cadence"),
    "english": ("en-GB", "Dry British wit and crisp RP cadence"),
    "jarvis": ("en-GB", "Dry British wit and crisp RP cadence"),
    "en-gb": ("en-GB", "Dry British wit and crisp RP cadence"),
    "australian": ("en-AU", "Relaxed, quick-witted Australian cadence"),
    "aussie": ("en-AU", "Relaxed, quick-witted Australian cadence"),
    "au": ("en-AU", "Relaxed, quick-witted Australian cadence"),
    "en-au": ("en-AU", "Relaxed, quick-witted Australian cadence"),
    "indian": ("en-IN", "Expressive Indian English cadence"),
    "india": ("en-IN", "Expressive Indian English cadence"),
    "en-in": ("en-IN", "Expressive Indian English cadence"),
    "american": ("en-US", ""),
    "us": ("en-US", ""),
    "neutral": ("en-US", ""),
    "default": ("en-US", ""),
    "normal": ("en-US", ""),
    "en-us": ("en-US", ""),
}


def get_voice_prefs() -> dict:
    if _VOICE_PREFS_PATH.exists():
        try:
            data = json.loads(_VOICE_PREFS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_orion_voice_prefs(
    voice: str | None = None,
    language_code: str | None = None,
    accent_style: str | None = None,
    temperature: float | None = None,
    enable_affective_dialog: bool | None = None,
) -> dict:
    prefs = get_voice_prefs()
    if voice is not None:
        prefs["voice"] = voice
    if language_code is not None:
        if language_code:
            prefs["language_code"] = language_code
        else:
            prefs.pop("language_code", None)
    if accent_style is not None:
        if accent_style:
            prefs["accent_style"] = accent_style
        else:
            prefs.pop("accent_style", None)
    if temperature is not None:
        prefs["temperature"] = float(temperature)
    if enable_affective_dialog is not None:
        prefs["enable_affective_dialog"] = bool(enable_affective_dialog)

    _VOICE_PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _VOICE_PREFS_PATH.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(prefs, indent=2))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, _VOICE_PREFS_PATH)
    return prefs


def resolve_voice_and_accent(
    voice: str | None = None,
    accent: str | None = None,
    style: str | None = None,
) -> dict:
    """Validates voice persona and maps accent/style inputs into BCP-47 locale + acting notes."""
    voice_out: str | None = None
    if voice is not None and str(voice).strip():
        raw_v = str(voice).strip()
        match = next((v for v in SUPPORTED_ORION_VOICES if v.lower() == raw_v.lower()), None)
        if not match:
            return {
                "ok": False,
                "error": (
                    f"Unknown voice '{raw_v}'. Supported voices are: "
                    + ", ".join(SUPPORTED_ORION_VOICES)
                    + "."
                ),
            }
        voice_out = match

    lang_out: str | None = None
    style_out: str | None = None
    raw_accent = (accent or "").strip()
    raw_style = (style or "").strip()
    is_clear_style = raw_style.lower() in ("clear", "reset", "none", "default", "normal")

    if raw_accent:
        key = raw_accent.lower().replace("_", "-")
        if key in ACCENT_LOCALE_MAP:
            lang_out, default_style = ACCENT_LOCALE_MAP[key]
            style_out = "" if is_clear_style else (raw_style or default_style)
        else:
            # Non-locale character/regional accent requested (e.g., Scottish, Pirate, French)
            style_out = "" if is_clear_style else (
                raw_style or f"Commit authentically to a {raw_accent} accent and cadence"
            )
    elif raw_style:
        if is_clear_style:
            lang_out = ""
            style_out = ""
        else:
            style_out = raw_style

    return {
        "ok": True,
        "voice": voice_out,
        "language_code": lang_out,
        "accent_style": style_out,
    }


def get_orion_voice(default: str | None = None) -> str:
    return (
        os.getenv("ORION_VOICE")
        or get_voice_prefs().get("voice")
        or get_config().get("orion_voice")
        or default
        or DEFAULT_ORION_VOICE
    )


def get_orion_language_code(default: str = "") -> str:
    val = (
        os.getenv("ORION_LANGUAGE_CODE")
        or get_voice_prefs().get("language_code")
        or get_config().get("orion_language_code")
        or default
    )
    return str(val or "").strip()


def get_orion_accent_style(default: str = "") -> str:
    if "accent_style" in get_voice_prefs():
        return str(get_voice_prefs().get("accent_style") or "").strip()
    return str(os.getenv("ORION_ACCENT_STYLE") or get_config().get("orion_accent_style") or default).strip()


def get_orion_live_temperature(default: float = DEFAULT_ORION_LIVE_TEMPERATURE) -> float:
    raw = os.getenv("ORION_LIVE_TEMPERATURE")
    if raw is not None:
        try:
            return max(0.0, min(2.0, float(raw)))
        except ValueError:
            pass
    pref = get_voice_prefs().get("temperature")
    if pref is not None:
        try:
            return max(0.0, min(2.0, float(pref)))
        except (TypeError, ValueError):
            pass
    cfg = get_config().get("orion_live_temperature")
    if cfg is not None:
        try:
            return max(0.0, min(2.0, float(cfg)))
        except (TypeError, ValueError):
            pass
    return default


def get_orion_affective_dialog(default: bool = DEFAULT_ORION_AFFECTIVE_DIALOG) -> bool:
    raw = os.getenv("ORION_AFFECTIVE_DIALOG")
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    pref = get_voice_prefs().get("enable_affective_dialog")
    if pref is not None:
        return bool(pref)
    cfg = get_config().get("orion_affective_dialog")
    if cfg is not None:
        return bool(cfg)
    return default


_TRAVEL_PREFS_PATH = Path(__file__).parent.parent / "data" / "travel_prefs.json"
_TRAVEL_PREFS_LOCK_PATH = Path(__file__).parent.parent / "data" / ".travel_prefs.lock"


def _sanitize_travel_prefs(raw: object) -> dict:
    if not isinstance(raw, dict):
        return {
            "student": False,
            "card_programs": [],
            "show_web_coupon_links": True,
        }

    student_val = raw.get("student")
    student = student_val if isinstance(student_val, bool) else False

    raw_cards = raw.get("card_programs")
    card_programs: list[str] = []
    if isinstance(raw_cards, (list, tuple)):
        seen: set[str] = set()
        for item in raw_cards:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned:
                    key = cleaned.lower()
                    if key not in seen:
                        seen.add(key)
                        card_programs.append(cleaned)

    links_val = raw.get("show_web_coupon_links")
    show_web_coupon_links = links_val if isinstance(links_val, bool) else True

    return {
        "student": student,
        "card_programs": card_programs,
        "show_web_coupon_links": show_web_coupon_links,
    }


def _read_travel_prefs_unlocked() -> dict:
    if _TRAVEL_PREFS_PATH.exists():
        try:
            data = json.loads(_TRAVEL_PREFS_PATH.read_text(encoding="utf-8"))
            return _sanitize_travel_prefs(data)
        except Exception:
            pass
    return _sanitize_travel_prefs(None)


def get_travel_prefs() -> dict:
    _TRAVEL_PREFS_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        return _read_travel_prefs_unlocked()
    with open(_TRAVEL_PREFS_LOCK_PATH, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_SH)
        try:
            return _read_travel_prefs_unlocked()
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def save_travel_prefs(
    student: bool | dict | None = None,
    card_programs: list[str] | tuple[str, ...] | None = None,
    show_web_coupon_links: bool | None = None,
    **_: object,
) -> dict:
    import threading

    _TRAVEL_PREFS_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    _TRAVEL_PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)

    def _apply_and_write() -> dict:
        current = _read_travel_prefs_unlocked()
        candidate = dict(current)

        if isinstance(student, dict):
            if student.get("student") is not None:
                candidate["student"] = student["student"]
            if student.get("card_programs") is not None:
                candidate["card_programs"] = student["card_programs"]
            if student.get("show_web_coupon_links") is not None:
                candidate["show_web_coupon_links"] = student["show_web_coupon_links"]
        elif student is not None:
            candidate["student"] = student

        if card_programs is not None:
            candidate["card_programs"] = card_programs
        if show_web_coupon_links is not None:
            candidate["show_web_coupon_links"] = show_web_coupon_links

        sanitized = _sanitize_travel_prefs(candidate)
        tmp_path = _TRAVEL_PREFS_PATH.parent / (
            f".{_TRAVEL_PREFS_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(sanitized, indent=2))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, _TRAVEL_PREFS_PATH)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise
        return sanitized

    if fcntl is None:
        return _apply_and_write()
    with open(_TRAVEL_PREFS_LOCK_PATH, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            return _apply_and_write()
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def get_git_sync_local_root() -> Path:
    raw = os.getenv("GIT_SYNC_LOCAL_ROOT") or get_config().get("git_sync_local_root") or ""
    if str(raw).strip():
        return Path(str(raw).strip()).expanduser()
    return Path.home() / "Downloads"


def get_git_sync_server_ssh() -> str:
    explicit = os.getenv("GIT_SYNC_SERVER_SSH") or get_config().get("git_sync_server_ssh") or ""
    if str(explicit).strip():
        return str(explicit).strip()
    cfg = get_config()
    raw_host = str(os.getenv("REMOTE_LLM_HOST") or cfg.get("remote_llm_host") or "").strip()
    if not raw_host:
        return ""
    host = raw_host
    if "://" in host:
        host = host.split("://", 1)[1]
    host = host.split("/", 1)[0].split(":", 1)[0].strip()
    if not host:
        return ""
    user = str(
        os.getenv("REMOTE_LLM_USER")
        or cfg.get("remote_llm_user")
        or os.getenv("USER")
        or ""
    ).strip()
    return f"{user}@{host}" if user else host


def get_git_sync_server_root() -> str:
    raw = os.getenv("GIT_SYNC_SERVER_ROOT") or get_config().get("git_sync_server_root") or ""
    return str(raw).strip() or "~/Downloads"


def get_git_sync_owner() -> str:
    raw = os.getenv("GIT_SYNC_OWNER") or get_config().get("git_sync_owner") or ""
    return str(raw).strip() or "agrimkasaju"


def get_git_sync_repos() -> list[str]:
    env_val = os.getenv("GIT_SYNC_REPOS")
    raw = env_val if env_val is not None else get_config().get("git_sync_repos")
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str) and raw.strip():
        return [part.strip() for part in raw.split(",") if part.strip()]
    return []


def get_git_sync_ssh_timeout() -> int:
    raw = os.getenv("GIT_SYNC_SSH_TIMEOUT") or get_config().get("git_sync_ssh_timeout")
    try:
        val = int(raw) if raw is not None and str(raw).strip() != "" else 3
        return max(1, min(val, 30))
    except (TypeError, ValueError):
        return 3
