from __future__ import annotations
import os
os.environ["PYTHONWARNINGS"] = "ignore"
# Keep ONNX Runtime / OpenBLAS single-threaded to avoid spawning ~22 idle worker threads
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")

import warnings
warnings.filterwarnings("ignore")
warnings.filterwarnings("ignore", category=DeprecationWarning)

import asyncio
import threading
import json
import subprocess
import sys
import time
import traceback
import signal
from pathlib import Path

def _ensure_display_environment():
    """Auto-detect and fix DISPLAY and WAYLAND_DISPLAY for Linux graphical sessions."""
    if sys.platform != "linux":
        return
    import socket

    def is_x_socket_alive(disp: str) -> bool:
        try:
            dno = disp.split(":")[-1].split(".")[0]
            sock = f"/tmp/.X11-unix/X{dno}"
            if not os.path.exists(sock):
                return False
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.3)
            s.connect(sock)
            s.close()
            return True
        except Exception:
            return False

    current_disp = os.environ.get("DISPLAY")
    if not current_disp or not is_x_socket_alive(current_disp):
        if os.path.isdir("/tmp/.X11-unix"):
            for entry in sorted(os.listdir("/tmp/.X11-unix")):
                if entry.startswith("X") and entry[1:].isdigit():
                    candidate = f":{entry[1:]}"
                    if is_x_socket_alive(candidate):
                        os.environ["DISPLAY"] = candidate
                        break

    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    os.environ["XDG_RUNTIME_DIR"] = runtime_dir
    current_wayland = os.environ.get("WAYLAND_DISPLAY")
    if not current_wayland or not os.path.exists(os.path.join(runtime_dir, current_wayland)):
        for name in ("wayland-0", "wayland-1", "wayland-2"):
            if os.path.exists(os.path.join(runtime_dir, name)):
                os.environ["WAYLAND_DISPLAY"] = name
                break

_ensure_display_environment()

import re
import numpy as np
from scipy import signal as dsp
if __name__ == "__main__":
    try:
        from core.noiro_aec import ensure_anubis_aec_nodes
        ensure_anubis_aec_nodes(pactl_wait_sec=5.0)
    except Exception as _aec_pre_exc:
        print(f"[AUDIO AEC] ⚠️ Pre-import AEC node setup warning: {_aec_pre_exc}")
import sounddevice as sd
from google import genai
from google.genai import types
from ui import JarvisUI
from noiro_client import (
    NoiroOfflineError,
    detect_persona_switch,
    is_noiro_self_echo,
    is_noiro_stop_command,
    noiro_client,
)
from core.audio_analyzer import analyze_audio_frame
from core.noiro_aec import ensure_anubis_aec
from core.noiro_stt import NoiroVoiceVAD, noiro_stt
from core.noiro_voice import noiro_voice
from config import (
    SUPPORTED_ORION_VOICES,
    get_gemini_live_model,
    get_orion_accent_style,
    get_orion_affective_dialog,
    get_orion_language_code,
    get_orion_live_temperature,
    get_orion_voice,
    resolve_voice_and_accent,
    save_orion_voice_prefs,
)
from memory.memory_manager import (
    load_memory, update_memory, delete_memory, get_memory,
    canonicalize_key, is_protected_key, MemoryConfirmationGate,
    format_memory_for_prompt, should_extract_memory, extract_memory,
    VALID_CATEGORIES,
)

from actions.file_processor import file_processor
from actions.flight_finder     import flight_finder
from actions.open_app          import open_app
from actions.weather_report    import weather_action
from actions.send_message      import send_message
from actions.reminder          import reminder
from actions.computer_settings import computer_settings
from actions.screen_processor  import screen_process
from actions.youtube_video     import youtube_video
from actions.desktop           import desktop_control
from actions.browser_control   import browser_control
from actions.file_controller   import file_controller
from actions.code_helper       import code_helper
from actions.dev_agent         import dev_agent
from actions.antigravity_coding import antigravity_coding
from actions.web_search        import web_search as web_search_action
from actions.computer_control  import computer_control
from core.wake_word import WakeWordListener
from job_bridge import bridge

ui_instance = None


def on_wake_word_detected():
    if ui_instance is not None:
        if hasattr(ui_instance, 'orion') and ui_instance.orion:
            try:
                ui_instance.orion.notify_wake()
            except Exception as e:
                print(f"[ORION] ⚠️ notify_wake error: {e}")
        ui_instance.wake_signal.emit()

def wake_from_signal(signum, frame):
    """Triggered when COSMIC DE sends the SIGUSR1 signal."""
    print("\n⌨️ [ANUBIS]: COSMIC shortcut detected! Waking Orion...")
    on_wake_word_detected()

class ShortcutListener:
    def __init__(self, callback):
        self.callback = callback
        self.listener = None

    def on_activate(self):
        print("\n⌨️ [ANUBIS]: Shortcut detected! Waking Orion...")
        self.callback()

def get_base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


BASE_DIR = get_base_dir()

def _resolve_config_path() -> Path:
    config_sub = BASE_DIR / "config" / "api_keys.json"
    if config_sub.exists():
        return config_sub
    return BASE_DIR / "api_keys.json"

API_CONFIG_PATH = _resolve_config_path()

PROMPT_PATH     = BASE_DIR / "core" / "prompt.txt"
LIVE_MODEL = get_gemini_live_model().replace("models/", "")
CHANNELS            = 1
SEND_SAMPLE_RATE    = 16000
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE          = 1024


def _get_api_key() -> str:
    if not API_CONFIG_PATH.exists():
        return ""
    try:
        with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data.get("gemini_api_key", "").strip()
    except Exception:
        return ""


def _load_system_prompt() -> str:
    try:
        return PROMPT_PATH.read_text(encoding="utf-8")
    except Exception:
        return (
            "You are ORION, an advanced AI assistant. "
            "Be concise, direct, and always use the provided tools to complete tasks. "
            "CRITICAL RULE: You HAVE live internet and real-time market access through your tools. "
            "If a user asks about general market conditions, tech stocks, or news, you MUST immediately use the `web_search` tool to find the answer. "
            "If a user asks about a specific company or stock, you MUST immediately use the `get_stock_analysis` tool to fetch its data. "
            "NEVER claim you lack live access, and NEVER tell the user to check news sources like Bloomberg or CNBC themselves. You must do the research for them."
        )
    
_last_memory_input = ""
_memory_async_lock = threading.Lock()

def _update_memory_async(user_text: str, jarvis_text: str) -> None:
    global _last_memory_input

    user_text   = (user_text   or "").strip()
    jarvis_text = (jarvis_text or "").strip()

    if len(user_text) < 5 or user_text == _last_memory_input:
        return

    with _memory_async_lock:
        if user_text == _last_memory_input:
            return
        _last_memory_input = user_text

        try:
            api_key = _get_api_key()
            if not should_extract_memory(user_text, jarvis_text, api_key):
                return
            data = extract_memory(user_text, jarvis_text, api_key)
            if data:
                update_memory(data, source="background")
                print(f"[Memory] ✅ {list(data.keys())}")
        except Exception as e:
            # Ignore rate limit errors so they don't stall the app thread
            if "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
                print("[Memory] ⏳ Rate limited on memory extraction — skipping silently.")
            else:
                print(f"[Memory] ⚠️ {e}")

TOOL_DECLARATIONS = [
    {
        "name": "open_app",
        "description": (
            "Opens any application on the computer (Linux / Pop!_OS / COSMIC). "
            "Use this whenever the user asks to open, launch, or start any app, "
            "terminal, settings, browser, files, code, or program. Always call this tool — never just say you opened it."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "app_name": {
                    "type": "STRING",
                    "description": "Exact name of the application (e.g. 'WhatsApp', 'Chrome', 'Spotify')"
                }
            },
            "required": ["app_name"]
        }
    },
    {
        "name": "web_search",
        "description": "Searches the web for any information, and optionally pulls up the top verified result in the desktop browser when explicitly requested.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query":        {"type": "STRING",  "description": "Search query (optional if mode='open_browser')"},
                "mode":         {"type": "STRING",  "description": "search (default) | compare | open_browser"},
                "open_browser": {"type": "BOOLEAN", "description": "Set true ONLY when the user asks to pull up, open, or show the web result in the browser."},
                "items":        {"type": "ARRAY",   "items": {"type": "STRING"}, "description": "Items to compare"},
                "aspect":       {"type": "STRING",  "description": "price | specs | reviews"}
            },
            "required": []
        }
    },
    {
        "name": "weather_report",
        "description": "Gives the weather report to user",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "city": {"type": "STRING", "description": "City name"}
            },
            "required": ["city"]
        }
    },
    {
        "name": "send_message",
        "description": "Sends a text message via WhatsApp, Telegram, or other messaging platform.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "receiver":     {"type": "STRING", "description": "Recipient contact name"},
                "message_text": {"type": "STRING", "description": "The message to send"},
                "platform":     {"type": "STRING", "description": "Platform: WhatsApp, Telegram, etc."}
            },
            "required": ["receiver", "message_text", "platform"]
        }
    },
    {
        "name": "reminder",
        "description": (
            "Manages reminders, Google Calendar events, and Google Tasks. "
            "Use to schedule single or daily/range recurring reminders, add/list/delete calendar events, "
            "or add/list/complete/delete to-do tasks. Can cancel or remove reminders using delete_reminder."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": (
                        "set_reminder | delete_reminder | add_event | delete_event | "
                        "list_events | add_task | list_tasks | complete_task | delete_task (default: set_reminder)"
                    )
                },
                "title":       {"type": "STRING", "description": "Event title or task description"},
                "message":     {"type": "STRING", "description": "Reminder text or event message (synonym for title)"},
                "query":       {"type": "STRING", "description": "Search keyword when deleting/canceling reminders, events, or tasks"},
                "date":        {"type": "STRING", "description": "Date YYYY-MM-DD, 'today', 'tomorrow', 'next Saturday', or range 'from today to next Saturday'"},
                "start_date":  {"type": "STRING", "description": "Start date for recurring or date-range reminders"},
                "end_date":    {"type": "STRING", "description": "End date for recurring or date-range reminders (e.g. 'next Saturday')"},
                "time":        {"type": "STRING", "description": "Start time in HH:MM format (24h) or '10:00 AM'"},
                "end_time":    {"type": "STRING", "description": "End time in HH:MM format for calendar events (optional)"},
                "days":        {"type": "INTEGER", "description": "Number of days ahead to query events (default: 1)"},
                "due_date":    {"type": "STRING", "description": "Due date for tasks (YYYY-MM-DD)"},
                "description": {"type": "STRING", "description": "Optional details or notes for events/tasks"}
            },
            "required": []
        }
    },
    {
        "name": "youtube_video",
        "description": (
            "Controls YouTube. Use for: playing videos, summarizing a video's content, "
            "getting video info, or showing trending videos."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "play | summarize | get_info | trending (default: play)"},
                "query":  {"type": "STRING", "description": "Search query for play action"},
                "save":   {"type": "BOOLEAN", "description": "Save summary to Notepad (summarize only)"},
                "region": {"type": "STRING", "description": "Country code for trending e.g. TR, US"},
                "url":    {"type": "STRING", "description": "Video URL for get_info action"},
            },
            "required": []
        }
    },
    {
        "name": "screen_process",
        "description": (
            "Captures and analyzes the screen or webcam image. "
            "MUST be called when user asks what is on screen, what you see, "
            "analyze my screen, look at camera, etc. "
            "You have NO visual ability without this tool. "
            "After calling this tool, stay SILENT — the vision module speaks directly."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "angle": {"type": "STRING", "description": "'screen' to capture display, 'camera' for webcam. Default: 'screen'"},
                "text":  {"type": "STRING", "description": "The question or instruction about the captured image"}
            },
            "required": ["text"]
        }
    },
    {
        "name": "computer_settings",
        "description": (
            "Controls the computer: volume, brightness, window management, keyboard shortcuts, "
            "typing text on screen, closing apps, fullscreen, dark mode, WiFi, restart, shutdown, suspend/sleep, "
            "scrolling, tab management, zoom, screenshots, lock screen, refresh/reload page. "
            "Use for ANY single computer control command. NEVER route to agent_task."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "The action to perform"},
                "description": {"type": "STRING", "description": "Natural language description of what to do"},
                "value":       {"type": "STRING", "description": "Optional value: volume level, text to type, etc."},
                "confirmed":   {"type": "BOOLEAN", "description": "Set to true ONLY when the human user has verbally confirmed a pending dangerous action (shutdown/restart/suspend) in a subsequent turn."}
            },
            "required": []
        }
    },
    {
        "name": "browser_control",
        "description": (
            "Automates in-page DOM interactions (clicking buttons, filling forms, scrolling, reading elements). "
            "Do NOT use this just to open a website, show images, search the web, or open the Stock Analyzer — "
            "use web_search(open_browser=True) or get_stock_analysis instead."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "go_to | search | click | type | scroll | fill_form | smart_click | smart_type | get_text | press | close"},
                "url":         {"type": "STRING", "description": "URL for go_to action"},
                "query":       {"type": "STRING", "description": "Search query for search action"},
                "selector":    {"type": "STRING", "description": "CSS selector for click/type"},
                "text":        {"type": "STRING", "description": "Text to click or type"},
                "description": {"type": "STRING", "description": "Element description for smart_click/smart_type"},
                "direction":   {"type": "STRING", "description": "up or down for scroll"},
                "key":         {"type": "STRING", "description": "Key name for press action"},
                "incognito":   {"type": "BOOLEAN", "description": "Open in private/incognito mode"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "confirm_job_application",
        "description": (
            "Confirms or rejects a pending job across both pipeline stages: "
            "1) Screening stage: confirms whether to scrape and process the job (action='approve' to scrape and tailor, 'skip' to ignore). "
            "2) Review stage: confirms whether to open the compiled application and job portal on desktop (action='approve' to open/submit, 'skip' to decline). "
            "Call when user responds yes, process, approve, open it, no, or skip."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "approve | reject | skip"
                }
            },
            "required": ["action"]
        }
    },
    {
        "name": "ai_job_search",
        "description": (
            "Manages the AI Job Search companion dashboard, application tailoring pipeline, and syncing applied/skipped jobs to Google Calendar. "
            "Call this when the user asks to open the job search dashboard, tailor an application, launch a scrape session, or post/sync applied/skipped jobs to Google Calendar (e.g. 'add my applied job to google calendar', 'sync jobs to calendar'). "
            "NEVER call this for general web lookups or researching companies/people—use web_search for web searches."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "launch | scrape | manual | sync_calendar"
                },
                "target": {
                    "type": "STRING",
                    "description": "Filter for sync_calendar: 'all' | 'applied' | 'skipped' (default: 'all')"
                },
                "url": {
                    "type": "STRING",
                    "description": "Optional job posting URL"
                }
            },
            "required": []
        }
    },
    {
        "name": "file_controller",
        "description": "Manages files and folders: list, create, delete, move, copy, rename, read, write, find, disk usage.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "list | create_file | create_folder | delete | move | copy | rename | read | write | find | largest | disk_usage | organize_desktop | info"},
                "path":        {"type": "STRING", "description": "File/folder path or shortcut: desktop, downloads, documents, home"},
                "destination": {"type": "STRING", "description": "Destination path for move/copy"},
                "new_name":    {"type": "STRING", "description": "New name for rename"},
                "content":     {"type": "STRING", "description": "Content for create_file/write"},
                "name":        {"type": "STRING", "description": "File name to search for"},
                "extension":   {"type": "STRING", "description": "File extension to search (e.g. .pdf)"},
                "count":       {"type": "INTEGER", "description": "Number of results for largest"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "desktop_control",
        "description": "Controls the desktop: wallpaper, organize, clean, list, stats.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "wallpaper | wallpaper_url | organize | clean | list | stats | task"},
                "path":   {"type": "STRING", "description": "Image path for wallpaper"},
                "url":    {"type": "STRING", "description": "Image URL for wallpaper_url"},
                "mode":   {"type": "STRING", "description": "by_type or by_date for organize"},
                "task":   {"type": "STRING", "description": "Natural language desktop task"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "code_helper",
        "description": "Writes, edits, explains, runs, or builds code files.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "write | edit | explain | run | build | auto (default: auto)"},
                "description": {"type": "STRING", "description": "What the code should do or what change to make"},
                "language":    {"type": "STRING", "description": "Programming language (default: python)"},
                "output_path": {"type": "STRING", "description": "Where to save the file"},
                "file_path":   {"type": "STRING", "description": "Path to existing file for edit/explain/run/build"},
                "code":        {"type": "STRING", "description": "Raw code string for explain"},
                "args":        {"type": "STRING", "description": "CLI arguments for run/build"},
                "timeout":     {"type": "INTEGER", "description": "Execution timeout in seconds (default: 30)"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "dev_agent",
        "description": "Builds complete multi-file projects from scratch: plans, writes files, installs deps, opens VSCode, runs and fixes errors.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "description":  {"type": "STRING", "description": "What the project should do"},
                "language":     {"type": "STRING", "description": "Programming language (default: python)"},
                "project_name": {"type": "STRING", "description": "Optional project folder name"},
                "timeout":      {"type": "INTEGER", "description": "Run timeout in seconds (default: 30)"},
            },
            "required": ["description"]
        }
    },
    {
        "name": "antigravity_coding",
        "description": "Runs a sandboxed coding task using Google Antigravity CLI (agy) inside a restricted project workspace.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":       {"type": "STRING", "description": "explain | review | analyze | edit | build | write | optimize"},
                "description":  {"type": "STRING", "description": "What Antigravity should inspect, write, or change"},
                "project_name": {"type": "STRING", "description": "Project folder inside the Antigravity workspace"},
                "file_path":    {"type": "STRING", "description": "Optional file inside the Antigravity workspace"},
                "language":     {"type": "STRING", "description": "Optional programming language"},
                "code":         {"type": "STRING", "description": "Optional code to inspect"},
                "timeout":      {"type": "INTEGER", "description": "Optional timeout in seconds"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "agent_task",
        "description": (
            "Executes complex multi-step tasks requiring multiple different tools. "
            "Examples: 'research X and save to file', 'find and organize files'. "
            "ALWAYS call this tool for any multi-step task. "
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "goal":     {"type": "STRING", "description": "Complete description of what to accomplish"},
                "priority": {"type": "STRING", "description": "low | normal | high (default: normal)"}
            },
            "required": ["goal"]
        }
    },
    {
        "name": "computer_control",
        "description": "Direct computer control: type, click, hotkeys, scroll, move mouse, screenshots, find elements on screen.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":      {"type": "STRING", "description": "type | smart_type | click | double_click | right_click | hotkey | press | scroll | move | copy | paste | screenshot | wait | clear_field | focus_window | screen_find | screen_click | random_data | user_data"},
                "text":        {"type": "STRING", "description": "Text to type or paste"},
                "x":           {"type": "INTEGER", "description": "X coordinate"},
                "y":           {"type": "INTEGER", "description": "Y coordinate"},
                "keys":        {"type": "STRING", "description": "Key combination e.g. 'ctrl+c'"},
                "key":         {"type": "STRING", "description": "Single key e.g. 'enter'"},
                "direction":   {"type": "STRING", "description": "up | down | left | right"},
                "amount":      {"type": "INTEGER", "description": "Scroll amount (default: 3)"},
                "seconds":     {"type": "NUMBER",  "description": "Seconds to wait"},
                "title":       {"type": "STRING",  "description": "Window title for focus_window"},
                "description": {"type": "STRING",  "description": "Element description for screen_find/screen_click"},
                "type":        {"type": "STRING",  "description": "Data type for random_data"},
                "field":       {"type": "STRING",  "description": "Field for user_data: name|email|city"},
                "clear_first": {"type": "BOOLEAN", "description": "Clear field before typing (default: true)"},
                "path":        {"type": "STRING",  "description": "Save path for screenshot"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "flight_finder",
        "description": (
            "Searches Google Flights for exact dates or flexible month/date windows, finds the cheapest "
            "price range and best dates, or opens the last found flight in the desktop browser."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origin":       {"type": "STRING",  "description": "Departure city or airport code"},
                "destination":  {"type": "STRING",  "description": "Arrival city, airport code, or country"},
                "mode":         {"type": "STRING",  "description": "exact | range | open_browser"},
                "trip_type":    {"type": "STRING",  "description": "one_way | round_trip"},
                "date":         {"type": "STRING",  "description": "Departure date or range start date"},
                "date_end":     {"type": "STRING",  "description": "End of flexible departure window (e.g. 2027-09-05)"},
                "return_date":  {"type": "STRING",  "description": "Exact return date for round trips (leave empty for one-way)"},
                "search_month": {"type": "STRING",  "description": "Start month for flexible range scan (e.g. 'September 2027')"},
                "end_month":    {"type": "STRING",  "description": "Optional end month for multi-month scan (e.g. 'November 2027')"},
                "trip_days":    {"type": "STRING",  "description": "Round-trip stay length for range scans: e.g. '7', '14', '21', '30', or '7,14,21'"},
                "passengers":   {"type": "INTEGER", "description": "Number of passengers (default: 1)"},
                "cabin":        {"type": "STRING",  "description": "economy | premium | business | first"},
                "carry_on":     {"type": "INTEGER", "description": "Number of carry-on bags requested (e.g. 1)"},
                "checked_bags": {"type": "INTEGER", "description": "Number of checked bags requested (e.g. 1)"},
                "airline":      {"type": "STRING",  "description": "Specific airline name if user asked (e.g. Air Canada, WestJet)"},
                "student":      {"type": "BOOLEAN", "description": "Highlight verified airline student/youth discount programs for returned carriers"},
                "currency":     {"type": "STRING",  "description": "Currency code: CAD (default) or USD"},
                "open_browser": {"type": "BOOLEAN", "description": "Open the found or cached Google Flights link in desktop browser"},
                "save":         {"type": "BOOLEAN", "description": "Save results to Desktop file"},
            },
            "required": ["origin", "destination"]
        }
    },
    {
        "name": "flight_tracker",
        "description": (
            "Sets up, lists, or stops autonomous background flight price tracking for exact dates or "
            "flexible month/date ranges. Use action='cancel' or 'stop' to stop tracking."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action":       {"type": "STRING",  "description": "track | list | cancel | stop | sync_calendar"},
                "mode":         {"type": "STRING",  "description": "exact | flexible"},
                "trip_type":    {"type": "STRING",  "description": "one_way | round_trip"},
                "origin":       {"type": "STRING",  "description": "Departure city or airport code (optional when cancelling)"},
                "destination":  {"type": "STRING",  "description": "Arrival city or airport code (optional when cancelling)"},
                "date":         {"type": "STRING",  "description": "Departure date or window start date"},
                "date_end":     {"type": "STRING",  "description": "End of flexible window"},
                "return_date":  {"type": "STRING",  "description": "Return date for exact round trips"},
                "search_month": {"type": "STRING",  "description": "Month to track in flexible mode (e.g. 'September 2027')"},
                "end_month":    {"type": "STRING",  "description": "Optional end month for multi-month flexible tracking"},
                "trip_days":    {"type": "STRING",  "description": "Stay duration in days for flexible round-trip tracking (e.g. '14')"},
                "end_date":     {"type": "STRING",  "description": "When to stop polling (e.g. 'next Saturday', '2027-09-30')"},
                "carry_on":     {"type": "INTEGER", "description": "Number of carry-on bags (default: 0)"},
                "checked_bags": {"type": "INTEGER", "description": "Number of checked bags (default: 0)"},
                "airline":      {"type": "STRING",  "description": "Optional airline filter (e.g. Air Canada, WestJet)"},
                "currency":     {"type": "STRING",  "description": "Currency code: CAD (default) or USD"},
            },
            "required": ["action"]
        }
    },
    {
        "name": "file_processor",
        "description": (
            "Processes any file that the user has uploaded or dropped onto the interface. "
            "Use this when the user refers to an uploaded file and wants an action on it. "
            "Supports: images (describe/ocr/resize/compress/convert), "
            "PDFs (summarize/extract_text/to_word), "
            "Word docs & text files (summarize/fix/reformat/translate), "
            "CSV/Excel (analyze/stats/filter/sort/convert), "
            "JSON/XML (validate/format/analyze), "
            "code files (explain/review/fix/optimize/run/document/test), "
            "audio (transcribe/trim/convert/info), "
            "video (trim/extract_audio/extract_frame/compress/transcribe/info), "
            "archives (list/extract), "
            "presentations (summarize/extract_text). "
            "ALWAYS call this tool when a file has been uploaded and the user gives a command about it. "
            "If the user's command is ambiguous, pick the most logical action for that file type."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "file_path": {
                    "type": "STRING",
                    "description": "Full path to the uploaded file. Leave empty to use the currently uploaded file."
                },
                "action": {
                    "type": "STRING",
                    "description": (
                        "What to do with the file. Examples by type:\n"
                        "image: describe | ocr | resize | compress | convert | info\n"
                        "pdf: summarize | extract_text | to_word | info\n"
                        "docx/txt: summarize | fix | reformat | translate_hint | word_count | to_bullet\n"
                        "csv/excel: analyze | stats | filter | sort | convert | info\n"
                        "json: validate | format | analyze | to_csv\n"
                        "code: explain | review | fix | optimize | run | document | test\n"
                        "audio: transcribe | trim | convert | info\n"
                        "video: trim | extract_audio | extract_frame | compress | transcribe | info | convert\n"
                        "archive: list | extract\n"
                        "pptx: summarize | extract_text | analyze"
                    )
                },
                "instruction": {
                    "type": "STRING",
                    "description": "Free-form instruction if action doesn't cover it. E.g. 'translate this to Turkish', 'find all email addresses'"
                },
                "format": {
                    "type": "STRING",
                    "description": "Target format for conversion. E.g. 'mp3', 'pdf', 'csv', 'png'"
                },
                "width":     {"type": "INTEGER", "description": "Target width for image resize"},
                "height":    {"type": "INTEGER", "description": "Target height for image resize"},
                "scale":     {"type": "NUMBER",  "description": "Scale factor for image resize (e.g. 0.5)"},
                "quality":   {"type": "INTEGER", "description": "Quality 1-100 for image/video compress"},
                "start":     {"type": "STRING",  "description": "Start time for trim: seconds or HH:MM:SS"},
                "end":       {"type": "STRING",  "description": "End time for trim: seconds or HH:MM:SS"},
                "timestamp": {"type": "STRING",  "description": "Timestamp for video frame extraction HH:MM:SS"},
                "column":    {"type": "STRING",  "description": "Column name for CSV filter/sort"},
                "value":     {"type": "STRING",  "description": "Filter value for CSV filter"},
                "condition": {"type": "STRING",  "description": "Filter condition: equals|contains|gt|lt"},
                "ascending": {"type": "BOOLEAN", "description": "Sort order for CSV sort (default: true)"},
                "save":      {"type": "BOOLEAN", "description": "Save result to file (default: true)"},
                "destination": {"type": "STRING", "description": "Output folder for archive extract"},
            },
            "required": []
        }
    },
    {
        "name": "shutdown_orion",
        "description": (
            "Shuts down the assistant completely. "
            "Call this ONLY when the user explicitly asks to exit, quit, close, or shut down the assistant "
            "(e.g. 'shut down Orion', 'exit', 'quit', 'goodbye'). "
            "NEVER call this when the user says 'stop', 'pause', 'hold on', or interrupts your speech. "
            "The user can say this in ANY language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        }
    },
    {
        "name": "get_memory",
        "description": (
            "Read the user's live long-term memory from disk. "
            "Call this before answering questions about who the user is, their family, or what is currently saved "
            "whenever you are unsure or after a recent memory edit."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {
                    "type": "STRING",
                    "description": "Optional category filter (identity, personality, preferences, projects, relationships, wishes, notes)."
                },
                "query": {
                    "type": "STRING",
                    "description": "Optional case-insensitive substring filter."
                },
            },
        }
    },
    {
        "name": "save_memory",
        "description": (
            "Save or update an important personal fact about the user in long-term memory. "
            "Reuse existing canonical keys when updating a fact instead of creating duplicates. "
            "Protected core memory (identity.* and core family like mother/father/brother/sister) CANNOT be overwritten "
            "without explicit user confirmation: if this returns status='confirmation_required', ask the user out loud "
            "and STOP, then pass confirmed=true ONLY after the user confirms in their next turn. "
            "Do NOT call for: jokes, sarcastic banter, weather, reminders, searches, or one-time commands. "
            "Values must be in English regardless of the conversation language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {
                    "type": "STRING",
                    "description": (
                        "identity — user's own name, age, birthday, city, job, language, nationality | "
                        "personality — tone of voice, slang preferences, speaking vibe, humor, companion traits | "
                        "preferences — favorite food/color/music/film/game/sport, hobbies | "
                        "projects — active projects, goals, things being built | "
                        "relationships — friends, family, partner, colleagues (separate people, NOT the user) | "
                        "wishes — future plans, things to buy, travel dreams | "
                        "notes — habits, schedule, anything else worth remembering"
                    )
                },
                "key":       {"type": "STRING", "description": "Short snake_case key (e.g. name, mother, father, brother)"},
                "value":     {"type": "STRING", "description": "Concise value in English"},
                "confirmed": {"type": "BOOLEAN", "description": "Set true ONLY after the user explicitly confirms in a subsequent turn when modifying protected core memory."},
            },
            "required": ["category", "key", "value"]
        }
    },
    {
        "name": "delete_memory",
        "description": (
            "Delete erroneous, outdated, duplicate, or unwanted entries from long-term memory. "
            "You can delete by exact category + key, by key across categories, or by a case-insensitive "
            "substring query (e.g. query='Meena') to remove all matching entries. "
            "If any matched entry is protected core memory (identity.* or core family), this returns "
            "status='confirmation_required' — ask the user out loud and pass confirmed=true ONLY after they confirm. "
            "NEVER claim you deleted or purged memory without calling this tool first."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {
                    "type": "STRING",
                    "description": "Optional category to scope deletion (identity, personality, preferences, projects, relationships, wishes, notes)."
                },
                "key": {
                    "type": "STRING",
                    "description": "Optional exact snake_case key to delete (e.g. mother)."
                },
                "query": {
                    "type": "STRING",
                    "description": "Optional case-insensitive substring (min 2 chars) matching key or value (e.g. 'Meena')."
                },
                "confirmed": {
                    "type": "BOOLEAN",
                    "description": "Set true ONLY after the user explicitly confirms in a subsequent turn when deleting protected core memory."
                },
            },
        }
    },
    {
        "name": "get_stock_analysis",
        "description": (
            "Fetches real-time price, financial metrics, analyst recommendations, and top news for a stock ticker "
            "using yfinance and opens the Stock Analyzer web app (http://localhost:8000). "
            "Call with symbol='' (empty) when the user says 'let's go analyze stocks' or 'open stock analyzer' without a ticker."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "symbol": {"type": "STRING", "description": "Stock ticker symbol (e.g. AAPL), or empty string to open the Stock Analyzer web app"}
            },
            "required": []
        }
    },
    {
        "name": "get_system_vitals",
        "description": (
            "Fetches real-time host system telemetry and hardware vitals on demand, "
            "including CPU utilization, RAM usage, GPU load/VRAM/temperature, "
            "CPU temperature, and overall performance status. "
            "Call this tool whenever the user asks about system status, vitals, hardware performance, loads, or temps."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "focus": {
                    "type": "STRING",
                    "description": "Optional focus area: 'all', 'cpu', 'memory', 'gpu', or 'thermals'. Defaults to 'all'.",
                    "enum": ["all", "cpu", "memory", "gpu", "thermals"]
                }
            },
            "required": []
        }
    },
    {
        "name": "change_voice",
        "description": (
            "Switches Orion's live audio voice persona (Fenrir, Charon, Puck, Orion, Orus, Aoede, Kore) "
            "and/or spoken accent/locale (british, australian, indian, american, or custom vocal acting style like scottish/pirate/clear), "
            "persists the preference, and immediately reconnects the live audio stream with the new voice."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "voice": {
                    "type": "STRING",
                    "description": "Optional Gemini Live voice name: Fenrir (deep/Ultron), Charon (dry/deadpan), Puck (playful/comedic), Orion, Orus, Aoede, or Kore."
                },
                "accent": {
                    "type": "STRING",
                    "description": "Optional spoken accent or locale: 'british', 'australian', 'indian', 'american', or a character accent."
                },
                "style": {
                    "type": "STRING",
                    "description": "Optional vocal acting direction or 'clear' to reset accent/style."
                }
            },
            "required": []
        }
    },
    {
        "name": "switch_persona",
        "description": (
            "Switches Desktop Anubis between 'orion' (default voice/tool mode) and 'noiro' "
            "(Orion's female local unfiltered alter-ego running on <LOCAL_HOST> with read-only /search and /stock). "
            "Call this IMMEDIATELY whenever the user asks to turn on, enable, activate, or switch to Noiro, "
            "abliterated mode, obliterated mode, unfiltered mode, uncensored mode, or voice transcriptions like "
            "'Neuro' or 'Neuron', and stay silent afterward. Call with 'orion' to switch back."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "persona": {
                    "type": "STRING",
                    "description": "Target persona mode: 'noiro' or 'orion'."
                }
            },
            "required": ["persona"]
        }
    },
    {
        "name": "github_sync",
        "description": (
            "Inspects and syncs active GitHub repositories in ~/Downloads across both this Host PC and the remote Server "
            "(when the server is online). Reports unpushed commits and uncommitted changes on both sides, fast-forward pulls "
            "clean behind repos, blocks pushes if both sides have different changes, and requires explicit verbal confirmation "
            "after previewing the exact branch (main vs non-main) and changes before pushing."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "list | status | sync | push | restart_service | cancel (default: sync)"
                },
                "repo": {
                    "type": "STRING",
                    "description": "Optional specific project folder name in ~/Downloads (e.g. Anubis, stock-analyzer)."
                },
                "include_all": {
                    "type": "BOOLEAN",
                    "description": "Set true to include third-party repos in ~/Downloads instead of only user-owned repos."
                },
                "confirmed": {
                    "type": "BOOLEAN",
                    "description": "Set to true ONLY when the user has verbally confirmed a pending push preview or remote service restart in a subsequent turn."
                },
                "token": {
                    "type": "STRING",
                    "description": "Optional confirmation token returned by the HALTED push preview."
                }
            },
            "required": []
        }
    },
]


def _boost_and_soft_limit_mic(
    filtered: np.ndarray,
    gain: float = 2.5,
    knee: float = 16000.0,
    ceiling: float = 31500.0,
) -> np.ndarray:
    """Applies linear mic gain below knee and smooth tanh compression above knee to prevent clipping."""
    amplified = np.asarray(filtered, dtype=np.float32) * float(gain)
    mag = np.abs(amplified)
    headroom = max(1.0, float(ceiling) - float(knee))
    limited = np.where(
        mag <= knee,
        amplified,
        np.sign(amplified) * (knee + headroom * np.tanh((mag - knee) / headroom)),
    )
    return np.clip(limited, -32768.0, 32767.0).astype(np.int16)


def _resolve_noiro_voice_barge_in(aec_active: bool) -> bool:
    """Resolves whether open-mic voice barge-in is enabled ('auto' follows PipeWire AEC status)."""
    raw = os.getenv("NOIRO_VOICE_BARGE_IN", "auto").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    return bool(aec_active)


class JarvisLive:

    def __init__(self, ui: JarvisUI):
        self.ui             = ui
        self.session        = None
        self.audio_in_queue = None
        self.out_queue      = None
        self._loop          = None
        self._is_speaking   = False
        self._is_thinking   = False
        self._turn_complete = True
        self._is_playing_chunk = False
        self._mic_unmute_after = 0.0
        self._speaking_lock = threading.Lock()
        self._mic_stream    = None  # Track active sounddevice input stream
        self._out_stream    = None  # Track active sounddevice output stream
        self._capture_desired = False
        self._capture_wakeup  = None  # asyncio.Event created on event loop
        self._session_ready   = None  # asyncio.Event created on event loop
        self._last_active_time = time.time()
        self._intentional_refresh = False
        self._spoke_before_tool_call = False
        self._affective_dialog_override: bool | None = None
        self._pending_voice_greeting: str | None = None
        self._active_voice: str = get_orion_voice()
        self._active_lang: str = get_orion_language_code()
        self._active_style: str = get_orion_accent_style()
        self._last_voice_switch_ts: float = 0.0
        self._active_persona: str = "orion"
        self._noiro_history: list[dict[str, str]] = []
        self._noiro_recent_links: list[dict[str, str]] = []
        self._noiro_lock = threading.Lock()
        self._noiro_state_lock = threading.Lock()
        self._noiro_stt_lock = threading.Lock()
        self._noiro_exec_sem = threading.Semaphore(1)
        self._noiro_turn_gen = 0
        self._noiro_active_abort = threading.Event()
        self._noiro_vad = NoiroVoiceVAD()
        self._noiro_barge_preserved = False
        self._aec_active: bool = False
        self._aec_input_device: int | None = None
        self._aec_output_device: int | None = None
        self._memory_tool_used_this_turn: bool = False
        self._memory_gate = MemoryConfirmationGate()
        self._aec_rebind_needed: bool = False
        self._last_aec_retry_ts: float = 0.0
        self._noiro_voice_barge_in = _resolve_noiro_voice_barge_in(aec_active=False)
        self._noiro_last_spoken_text: str = ""
        self._noiro_last_spoken_ts: float = 0.0
        self._noiro_barge_utterance: bool = False
        self._noiro_pending_user_prefix: str = ""
        self._noiro_pending_user_ts: float = 0.0
        self._noiro_tool_active: bool = False
        self.ui.on_text_command = self._on_text_command
        if hasattr(self.ui, "on_persona_toggle"):
            self.ui.on_persona_toggle = self.toggle_persona
        if hasattr(self.ui, "on_interrupt"):
            self.ui.on_interrupt = self.interrupt_active
        self._orion_playback_abort = threading.Event()
        self._orion_playback_rms: float = 0.0
        self._last_orion_interrupt_ts: float = 0.0
        self._orion_suppress_stale_audio: bool = False
        self._orion_suppress_last_ts: float = 0.0
        self._last_orion_user_transcript: str = ""
        noiro_voice.set_audio_level_callback(self._emit_audio_level)
        from core.loop_guard import ToolLoopGuard
        self._tool_loop_guard = ToolLoopGuard()
        if hasattr(self.ui, "_win"):
            win = self.ui._win
            self._capture_desired = bool(win.isVisible() and not win.isMinimized() and not self.ui.muted)
            win.on_audio_state_changed = self._set_audio_capture_enabled
        else:
            self._capture_desired = bool(not getattr(self.ui, "muted", False))

    def _set_audio_capture_enabled(self, enabled: bool):
        """Called from Qt thread when UI visibility or mute changes."""
        self._capture_desired = bool(enabled)
        if not self._capture_desired and self._active_persona == "noiro":
            self._noiro_vad.reset()
        if self._loop and self._capture_wakeup is not None:
            try:
                self._loop.call_soon_threadsafe(self._capture_wakeup.set)
            except Exception:
                pass

    def notify_wake(self):
        """Called when wake-word is detected or UI popped up."""
        now = time.time()
        idle = now - getattr(self, '_last_active_time', 0)
        ws = getattr(self.session, '_ws', None) if self.session else None
        ws_closed = (ws is None) or getattr(ws, 'closed', False)

        if ws_closed or idle > 75:
            print(f"[ORION] 🔄 Woke up (idle: {idle:.1f}s, closed: {ws_closed}). Ensuring fresh Gemini Live connection...")
            self.force_reconnect()
        else:
            self._flush_out_queue()
            self._last_active_time = now

    def force_reconnect(self):
        """Forces the current session to close cleanly so the TaskGroup exits and reconnects immediately."""
        self._intentional_refresh = True
        self._flush_out_queue()
        if self._loop and self.session and hasattr(self.session, '_ws') and self.session._ws:
            try:
                self._loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(self._close_session_ws())
                )
            except Exception as e:
                print(f"[ORION] ⚠️ Error forcing reconnect: {e}")

    async def _close_session_ws(self):
        if self.session and hasattr(self.session, '_ws') and self.session._ws:
            ws = self.session._ws
            try:
                await asyncio.wait_for(self.session.close(), timeout=1.5)
            except Exception:
                pass
            try:
                if hasattr(ws, 'transport') and ws.transport and not ws.transport.is_closing():
                    ws.transport.abort()
            except Exception:
                pass

    async def _watchdog(self):
        """Monitors session health (ping + idle refresh) before network rot."""
        while True:
            await asyncio.sleep(15)
            now = time.time()
            ws = getattr(self.session, '_ws', None) if self.session else None
            if ws is not None:
                if getattr(ws, 'closed', False):
                    raise ConnectionResetError("Gemini Live WebSocket closed")
                ping_fn = getattr(ws, 'ping', None)
                if callable(ping_fn):
                    try:
                        pong = ping_fn()
                        if asyncio.iscoroutine(pong):
                            await asyncio.wait_for(pong, timeout=3.0)
                    except Exception as pe:
                        print(f"[ORION] ⚠️ WebSocket keepalive ping failed: {pe}. Reconnecting...")
                        self._intentional_refresh = True
                        await self._close_session_ws()
                        raise ConnectionResetError(f"WebSocket ping failed: {pe}")

            ui_visible = self.ui._win.isVisible() if hasattr(self.ui, '_win') else True
            if not ui_visible:
                idle = now - getattr(self, '_last_active_time', now)
                if idle > 75:
                    print(f"[ORION] 💤 Idle while minimized for {idle:.0f}s. Refreshing connection proactively...")
                    self._intentional_refresh = True
                    await self._close_session_ws()
                    raise ConnectionResetError(f"Idle connection refresh after {idle:.0f}s")

    async def _send_text_reliable(self, text: str):
        """Send text/prompt to Gemini Live, waiting cleanly or retrying once if reconnecting."""
        for attempt in range(2):
            try:
                if self._session_ready is not None:
                    await asyncio.wait_for(self._session_ready.wait(), timeout=5.0)
                if not self.session:
                    raise ConnectionError("No active Gemini Live session")
                await asyncio.wait_for(
                    self.session.send(input=text, end_of_turn=True),
                    timeout=5.0,
                )
                self._last_active_time = time.time()
                return
            except Exception as e:
                print(f"[ORION] ⚠️ Send attempt {attempt + 1} failed: {e}")
                if attempt == 0:
                    self.force_reconnect()
                    await asyncio.sleep(0.4)
                else:
                    self.set_thinking(False)

    def _init_audio_aec(self, *, allow_reinit: bool = True) -> bool:
        """Initializes private PipeWire WebRTC AEC nodes and configures voice barge-in safely."""
        res = ensure_anubis_aec(allow_reinit=allow_reinit)
        self._last_aec_retry_ts = time.monotonic()
        self._aec_active = res.active
        self._aec_input_device = res.input_device
        self._aec_output_device = res.output_device
        noiro_voice.set_output_device(res.output_device)
        self._noiro_voice_barge_in = _resolve_noiro_voice_barge_in(aec_active=res.active)
        if res.active:
            print(
                f"[AUDIO AEC] ✅ PipeWire WebRTC AEC active "
                f"(in={res.input_device}, out={res.output_device}, barge_in={self._noiro_voice_barge_in})"
            )
        else:
            print(
                f"[AUDIO AEC] ℹ️ AEC unavailable ({res.reason}); voice barge_in={self._noiro_voice_barge_in}"
            )
        return res.active

    def _record_noiro_spoken(self, text: str, reset: bool = False) -> None:
        """Tracks Noiro's spoken text and timestamp under mutex for Layer-3 self-echo suppression."""
        clean = (text or "").strip()
        with self._noiro_state_lock:
            if reset:
                self._noiro_last_spoken_text = clean[-1200:]
            elif clean:
                self._noiro_last_spoken_text = f"{self._noiro_last_spoken_text} {clean}".strip()[-1200:]
            if clean or reset:
                self._noiro_last_spoken_ts = time.monotonic()

    def set_persona(self, target: str) -> str:
        """Switches Desktop Anubis between ORION and NOIRO (local unfiltered mode)."""
        desired = "noiro" if str(target).strip().lower() == "noiro" else "orion"
        if desired == "noiro":
            health = noiro_client.check_health(timeout=1.5)
            if not health.get("online"):
                msg = (
                    f"Noiro offline ({health.get('url')} unreachable: {health.get('error')}). "
                    "Staying on ORION."
                )
                self.ui.write_log(f"SYS: {msg}")
                return msg
            self._active_persona = "noiro"
            self._flush_out_queue()
            self.stop_speaking()
            self._noiro_vad.reset()
            if hasattr(self.ui, "_win"):
                win = self.ui._win
                self._set_audio_capture_enabled(
                    bool(win.isVisible() and not win.isMinimized() and not self.ui.muted)
                )
            else:
                self._set_audio_capture_enabled(not getattr(self.ui, "muted", False))
            if hasattr(self.ui, "set_persona"):
                self.ui.set_persona("noiro")
            self.ui.set_state("MUTED" if getattr(self.ui, "muted", False) else "LISTENING")
            self.ui.write_log(
                "SYS: N.O.I.R.O active — local voice mic & female TTS enabled (say 'back to Orion' or /orion to exit)."
            )

            with self._noiro_state_lock:
                self._noiro_turn_gen += 1
                self._noiro_active_abort.set()
                self._noiro_active_abort = threading.Event()
                greet_gen = self._noiro_turn_gen
                greet_abort = self._noiro_active_abort
                self._noiro_barge_preserved = False

            if not self._aec_active:
                self._aec_rebind_needed = True
                if self._loop is not None and self._capture_wakeup is not None:
                    try:
                        self._loop.call_soon_threadsafe(self._capture_wakeup.set)
                    except Exception:
                        pass

            def _warmup_and_greet():
                self._noiro_vad.warmup()
                noiro_stt.warmup()
                if not noiro_voice.warmup():
                    return
                rebind_deadline = time.monotonic() + 0.5
                while self._aec_rebind_needed and time.monotonic() < rebind_deadline:
                    if greet_abort.is_set() or self._active_persona != "noiro":
                        return
                    time.sleep(0.05)
                with self._noiro_exec_sem:
                    with self._noiro_state_lock:
                        if self._active_persona != "noiro" or greet_gen != self._noiro_turn_gen or greet_abort.is_set():
                            return
                    self._record_noiro_spoken("Noiro online. Speak plainly.", reset=True)
                    noiro_voice.speak_sentence_stream(
                        [("polite_cold", "Noiro online. Speak plainly.")],
                        on_start=lambda: (
                            (self._noiro_vad.begin_playback_barge_in(), self.set_speaking(True))
                            if (self._active_persona == "noiro" and greet_gen == self._noiro_turn_gen and not greet_abort.is_set())
                            else None
                        ),
                        on_end=lambda: self._on_noiro_speech_end(turn_gen=greet_gen),
                        abort_event=greet_abort,
                    )

            threading.Thread(target=_warmup_and_greet, daemon=True).start()
            return "Switched to Noiro mode. Gemini Live isolated; local voice active. Stay completely silent now."

        self.interrupt_noiro(preserve_vad=False)
        self._clear_orion_stale_audio_suppression()
        self._turn_complete = True
        self._orion_playback_abort.clear()
        self._active_persona = "orion"
        if hasattr(self.ui, "set_persona"):
            self.ui.set_persona("orion")
        if hasattr(self.ui, "_win"):
            win = self.ui._win
            self._set_audio_capture_enabled(
                bool(win.isVisible() and not win.isMinimized() and not self.ui.muted)
            )
        else:
            self._set_audio_capture_enabled(not getattr(self.ui, "muted", False))
        if not self.ui.muted:
            self.ui.set_state("LISTENING")
        self.ui.write_log("SYS: O.R.I.O.N restored.")
        return "Switched back to Orion mode."

    def toggle_persona(self) -> str:
        next_persona = "orion" if self._active_persona == "noiro" else "noiro"
        return self.set_persona(next_persona)

    def _begin_noiro_turn(self) -> tuple[int, threading.Event]:
        """Atomically invalidates any older turn, allocates a fresh per-turn abort event, and stops playback."""
        with self._noiro_state_lock:
            self._noiro_active_abort.set()
            self._noiro_barge_preserved = False
            self._noiro_tool_active = False
            self._noiro_turn_gen += 1
            abort_ev = threading.Event()
            self._noiro_active_abort = abort_ev
            gen = self._noiro_turn_gen
        noiro_voice.stop()
        return gen, abort_ev

    def interrupt_noiro(self, preserve_vad: bool = False) -> None:
        """Immediately halts Noiro playback and active LLM streaming on barge-in or manual interrupt."""
        with self._noiro_state_lock:
            self._noiro_turn_gen += 1
            self._noiro_active_abort.set()
            self._noiro_tool_active = False
            self._noiro_barge_preserved = bool(preserve_vad)
            self._noiro_barge_utterance = bool(preserve_vad)
            if not preserve_vad:
                self._noiro_pending_user_prefix = ""
                self._noiro_pending_user_ts = 0.0
        noiro_voice.stop()
        self._mic_unmute_after = 0.0
        if not preserve_vad:
            self._noiro_vad.reset()
        self.set_speaking(False)
        self.set_thinking(False)

    def _on_noiro_speech_end(self, turn_gen: int | None = None) -> None:
        with self._noiro_state_lock:
            if turn_gen is not None and turn_gen != self._noiro_turn_gen:
                return
            preserved = self._noiro_barge_preserved
            self._noiro_barge_preserved = False
            if self._noiro_last_spoken_text:
                self._noiro_last_spoken_ts = time.monotonic()
        if preserved:
            self._mic_unmute_after = 0.0
        else:
            self._mic_unmute_after = time.monotonic() + 0.45
            self._noiro_vad.reset()
        self.set_speaking(False)
        self.set_thinking(False)

    def _dispatch_noiro_transcript_locked(
        self,
        transcript: str,
        my_gen: int,
        my_abort: threading.Event,
    ) -> None:
        """Handles a validated Noiro voice transcript; caller must hold _noiro_exec_sem."""
        self.ui.write_log(f"You: {transcript}")
        switch_target = detect_persona_switch(transcript)
        if switch_target == "orion":
            with self._noiro_state_lock:
                self._noiro_pending_user_prefix = ""
                self._noiro_pending_user_ts = 0.0
            self.set_thinking(False)
            self.set_persona("orion")
            return
        if is_noiro_stop_command(transcript):
            with self._noiro_state_lock:
                self._noiro_pending_user_prefix = ""
                self._noiro_pending_user_ts = 0.0
            self.set_thinking(False)
            self._noiro_vad.reset()
            self.ui.write_log("SYS: N.O.I.R.O paused.")
            if not getattr(self.ui, "muted", False):
                self.ui.set_state("LISTENING")
            return
        from core.noiro_tools import extract_noiro_stock_symbol, wants_browser_open

        fresh_command = bool(
            re.match(r"^(?:hey\s+)?noiro\b", transcript.strip(), re.IGNORECASE)
            or wants_browser_open(transcript)
            or extract_noiro_stock_symbol(transcript) is not None
        )
        with self._noiro_state_lock:
            if (
                not fresh_command
                and self._noiro_pending_user_prefix
                and (time.monotonic() - self._noiro_pending_user_ts) <= 8.0
            ):
                prefix = self._noiro_pending_user_prefix
                if transcript.lower() == prefix.lower():
                    effective_msg = transcript
                else:
                    effective_msg = f"{prefix} {transcript}".strip()
            else:
                effective_msg = transcript
            self._noiro_pending_user_prefix = effective_msg
            self._noiro_pending_user_ts = time.monotonic()
        self._run_noiro_turn_locked(effective_msg, my_gen, my_abort, speak_reply=True)

    def _handle_noiro_voice_utterance(self, audio_f32: np.ndarray) -> None:
        """Transcribes local Noiro mic speech via Whisper and handles the turn cleanly via mutex + Semaphore(1)."""
        with self._noiro_state_lock:
            from_barge_in = self._noiro_barge_utterance
            self._noiro_barge_utterance = False
            last_spoken_text = self._noiro_last_spoken_text
            last_spoken_ts = self._noiro_last_spoken_ts
            was_tool_active = self._noiro_tool_active

        try:
            with self._noiro_stt_lock:
                t0 = time.perf_counter()
                transcript = noiro_stt.transcribe(audio_f32)
                stt_ms = (time.perf_counter() - t0) * 1000.0
        except Exception as exc:
            print(f"[NOIRO VOICE] ⚠️ Utterance transcription failed: {exc}")
            return

        with self._noiro_state_lock:
            tool_busy = was_tool_active or self._noiro_tool_active
        tag = " (during tool)" if tool_busy else ""
        print(f"[NOIRO STT] 🎙️{tag} {len(audio_f32)/16000:.2f}s audio -> {stt_ms:.0f}ms: {transcript!r}")

        if (
            not transcript
            or self._active_persona != "noiro"
            or not self._capture_desired
            or getattr(self.ui, "muted", False)
        ):
            return

        recent_speech = bool(last_spoken_text) and (time.monotonic() - last_spoken_ts) <= 2.5
        if (from_barge_in or recent_speech) and is_noiro_self_echo(transcript, last_spoken_text):
            print(f"[NOIRO ECHO] 🔇 Suppressed self-echo transcript: {transcript!r}")
            return

        if tool_busy and not is_noiro_stop_command(transcript, from_barge_in=from_barge_in) and detect_persona_switch(transcript) != "orion":
            print(f"[NOIRO VOICE] ⏳ Ignored chatter during tool: {transcript!r}")
            return

        if is_noiro_stop_command(transcript, from_barge_in=from_barge_in):
            self.interrupt_noiro(preserve_vad=False)
            with self._noiro_state_lock:
                self._noiro_pending_user_prefix = ""
                self._noiro_pending_user_ts = 0.0
            self.ui.write_log(f"You: {transcript}")
            self.ui.write_log("SYS: N.O.I.R.O paused.")
            if not getattr(self.ui, "muted", False):
                self.ui.set_state("LISTENING")
            return

        my_gen, my_abort = self._begin_noiro_turn()
        with self._noiro_exec_sem:
            if (
                my_gen != self._noiro_turn_gen
                or my_abort.is_set()
                or self._active_persona != "noiro"
                or not self._capture_desired
                or getattr(self.ui, "muted", False)
            ):
                return
            try:
                self.set_thinking(True)
                self._dispatch_noiro_transcript_locked(transcript, my_gen, my_abort)
            except Exception as exc:
                print(f"[NOIRO VOICE] ⚠️ Utterance handling failed: {exc}")
                if my_gen == self._noiro_turn_gen:
                    self.set_thinking(False)

    def _handle_noiro_desktop_text(self, text: str, speak_reply: bool = True) -> str:
        """Handles a Noiro turn in Desktop Anubis cleanly serialized under Semaphore(1)."""
        clean_msg = text.strip()
        if not clean_msg:
            return ""
        if is_noiro_stop_command(clean_msg):
            self.interrupt_noiro(preserve_vad=False)
            self.ui.write_log("SYS: N.O.I.R.O paused.")
            return ""
        my_gen, my_abort = self._begin_noiro_turn()
        with self._noiro_exec_sem:
            if my_gen != self._noiro_turn_gen or my_abort.is_set() or self._active_persona != "noiro":
                return ""
            return self._run_noiro_turn_locked(clean_msg, my_gen, my_abort, speak_reply=speak_reply)

    def _run_noiro_turn_locked(
        self,
        clean_msg: str,
        my_gen: int,
        my_abort: threading.Event,
        speak_reply: bool = True,
    ) -> str:
        """Executes a single serialized Noiro LLM + TTS turn; caller must hold _noiro_exec_sem."""
        self.set_thinking(True)
        user_payload = clean_msg

        try:
            from actions.stock_actions import get_stock_analysis
            from actions.web_search import _ddg_search, _format_ddg
            from core.noiro_tools import (
                _extract_domain,
                build_tool_history_digest,
                rank_links_for_reply,
                resolve_noiro_tool_context,
                scrape_webpage,
                should_clear_recent_links,
            )

            tool_label: str | None = None

            with self._noiro_lock:
                tool_history = list(self._noiro_history)
                recent_links = list(self._noiro_recent_links)
            want_browser = any(
                phrase in clean_msg.lower()
                for phrase in ("open chart", "open dashboard", "show chart", "open stock")
            )
            turn_links: list[dict[str, str]] = []
            opened_urls: list[str] = []
            with self._noiro_state_lock:
                self._noiro_tool_active = True
            user_payload, tool_label = resolve_noiro_tool_context(
                clean_msg,
                tool_history,
                noiro_client_obj=noiro_client,
                stock_fn=get_stock_analysis,
                ddg_search_fn=_ddg_search,
                format_ddg_fn=_format_ddg,
                scrape_fn=scrape_webpage,
                launch_browser=want_browser,
                scrape_top_search=True,
                on_status=lambda msg: self.ui.write_log(f"SYS: {msg}"),
                allow_open_browser=True,
                desktop_mode=True,
                recent_links=recent_links,
                links_out=turn_links,
                opened_urls_out=opened_urls,
            )
            if tool_label is None:
                with self._noiro_state_lock:
                    self._noiro_tool_active = False

            if my_gen != self._noiro_turn_gen or my_abort.is_set() or self._active_persona != "noiro":
                return ""

            if turn_links:
                with self._noiro_lock:
                    self._noiro_recent_links = turn_links[:6]
            elif tool_label is None and should_clear_recent_links(clean_msg, recent_links):
                with self._noiro_lock:
                    self._noiro_recent_links = []
            for opened_u in opened_urls:
                dom = _extract_domain(opened_u) or "page"
                self.ui.write_log(f"SYS: Opened {dom} in browser.")
            if tool_label:
                print(f"[NOIRO TOOLS] 🛠️ Resolved ({tool_label})")

            with self._noiro_lock:
                history = list(self._noiro_history)
            msgs = history + [{"role": "user", "content": user_payload}]

            reply = ""
            mood = "polite_cold"
            spoke = False
            speech_started = False

            def _on_noiro_start() -> None:
                nonlocal speech_started
                with self._noiro_state_lock:
                    if my_gen != self._noiro_turn_gen or my_abort.is_set():
                        return
                    speech_started = True
                    self._noiro_pending_user_prefix = ""
                    self._noiro_pending_user_ts = 0.0
                    self._noiro_tool_active = False
                self._noiro_vad.begin_playback_barge_in()
                self.set_thinking(False)
                self.set_speaking(True)

            if speak_reply and self._active_persona == "noiro" and noiro_voice.is_available():
                collected_parts: list[str] = []

                def _stream_sentences():
                    first_chunk = True
                    for s_mood, s_text in noiro_client.chat_multi_turn_stream(
                        msgs, abort_event=my_abort
                    ):
                        collected_parts.append(s_text)
                        self._record_noiro_spoken(s_text, reset=first_chunk)
                        first_chunk = False
                        yield s_mood, s_text

                spoke = noiro_voice.speak_sentence_stream(
                    _stream_sentences(),
                    on_start=_on_noiro_start,
                    on_end=lambda: self._on_noiro_speech_end(turn_gen=my_gen),
                    abort_event=my_abort,
                )
                reply = " ".join(collected_parts).strip()
                if not reply and not spoke and not my_abort.is_set() and my_gen == self._noiro_turn_gen:
                    mood, reply = noiro_client.chat_multi_turn(msgs)
                    self._record_noiro_spoken(reply, reset=True)
                    spoke = bool(
                        noiro_voice.speak_streaming(
                            reply,
                            mood=mood,
                            on_start=_on_noiro_start,
                            on_end=lambda: self._on_noiro_speech_end(turn_gen=my_gen),
                            abort_event=my_abort,
                        )
                    )
            else:
                mood, reply = noiro_client.chat_multi_turn(msgs)
                if speak_reply and self._active_persona == "noiro" and not my_abort.is_set() and my_gen == self._noiro_turn_gen:
                    self._record_noiro_spoken(reply, reset=True)
                    spoke = bool(
                        noiro_voice.speak_streaming(
                            reply,
                            mood=mood,
                            on_start=_on_noiro_start,
                            on_end=lambda: self._on_noiro_speech_end(turn_gen=my_gen),
                            abort_event=my_abort,
                        )
                    )

            spoken_any = speech_started or spoke
            if reply and not (my_abort.is_set() and not spoken_any):
                if turn_links and not (tool_label or "").startswith(("link:", "stock:")):
                    ranked_links = rank_links_for_reply(turn_links, reply)
                    with self._noiro_lock:
                        self._noiro_recent_links = ranked_links[:6]
                if not my_abort.is_set() and my_gen == self._noiro_turn_gen:
                    with self._noiro_state_lock:
                        self._noiro_pending_user_prefix = ""
                        self._noiro_pending_user_ts = 0.0
                history_user_entry = build_tool_history_digest(clean_msg, tool_label, user_payload)
                with self._noiro_lock:
                    self._noiro_history.append({"role": "user", "content": history_user_entry})
                    self._noiro_history.append({"role": "assistant", "content": reply[:450]})
                    if len(self._noiro_history) > 10:
                        self._noiro_history = self._noiro_history[-10:]

                self.ui.write_log(f"Noiro: {reply}")
            elif my_abort.is_set() and not spoken_any:
                return ""
            return reply
        except NoiroOfflineError as exc:
            err_msg = f"Noiro offline ({exc}). No silent cloud fallback used."
            self.ui.write_log(f"ERR: {err_msg}")
            return err_msg
        finally:
            with self._noiro_state_lock:
                self._noiro_tool_active = False
            if my_gen == self._noiro_turn_gen:
                self.set_thinking(False)
                if not self._is_speaking and not getattr(self.ui, "muted", False):
                    self.ui.set_state("LISTENING")

    def _handle_orion_desktop_stock(self, text: str) -> str:
        """Deterministically executes `/stock <TICKER>` in Desktop Orion mode."""
        clean_cmd = (text or "").strip()
        m_stock = re.match(r"^/stock(?:\s+(.*))?$", clean_cmd, re.IGNORECASE)
        if not m_stock:
            return ""
        stock_arg = (m_stock.group(1) or "").strip()
        if not stock_arg:
            msg = "Usage: /stock <TICKER> (e.g., /stock NVDA or /stock AAPL)"
            self.ui.write_log(f"ORION: {msg}")
            return msg

        from core.noiro_tools import extract_noiro_stock_symbol

        sym = extract_noiro_stock_symbol(clean_cmd)
        if not sym:
            msg = f"Invalid ticker '{stock_arg}'. Usage: /stock <TICKER> (e.g., /stock NVDA or /stock AAPL)"
            self.ui.write_log(f"ORION: {msg}")
            return msg

        self.set_thinking(True)
        self.ui.write_log(f"SYS: Analyzing {sym}...")
        spoke = False
        try:
            from actions.stock_actions import get_stock_analysis

            raw_analysis = get_stock_analysis(sym, launch_browser=True)
            self.ui.write_log(f"ORION: {raw_analysis}")
            if self._loop and getattr(self, "session", None) is not None:
                spoke = True
                self.speak(
                    f"Deliver a concise spoken summary of this stock analysis for {sym} "
                    f"(strictly obey FINAL OPERATIONAL VERDICT, mention top good/bad news and dip-buy regime):\n"
                    f"{raw_analysis[:2500]}"
                )
            return raw_analysis
        except Exception as exc:
            err = f"Stock analysis failed for {sym}: {exc}"
            self.ui.write_log(f"ERR: {err}")
            return err
        finally:
            if not spoke:
                self.set_thinking(False)

    def _on_text_command(self, text: str):
        switch_target = detect_persona_switch(text)
        if switch_target in ("noiro", "orion"):
            threading.Thread(target=self.set_persona, args=(switch_target,), daemon=True).start()
            return
        if self._active_persona == "noiro":
            threading.Thread(target=self._handle_noiro_desktop_text, args=(text,), daemon=True).start()
            return

        clean_cmd = (text or "").strip()
        if re.match(r"^/stock(?:\s+.*)?$", clean_cmd, re.IGNORECASE):
            threading.Thread(target=self._handle_orion_desktop_stock, args=(clean_cmd,), daemon=True).start()
            return

        if not self._loop:
            return
        self._last_active_time = time.time()
        self.set_thinking(True)
        asyncio.run_coroutine_threadsafe(
            self._send_text_reliable(text),
            self._loop
        )

    def speak(self, text: str):
        if not self._loop:
            return
        self._last_active_time = time.time()
        self.set_thinking(True)
        asyncio.run_coroutine_threadsafe(
            self._send_text_reliable(text),
            self._loop
        )

    def set_speaking(self, value: bool):
        with self._speaking_lock:
            self._is_speaking = value
        if value:
            self._flush_out_queue()
            self.ui.set_state("SPEAKING")
        elif not self._is_thinking and not self.ui.muted:
            self.ui.set_state("LISTENING")

    def set_thinking(self, value: bool):
        with self._speaking_lock:
            self._is_thinking = value
        if value:
            self._flush_out_queue()
            self.ui.set_state("THINKING")
        elif not self._is_speaking and not self.ui.muted:
            self.ui.set_state("LISTENING")

    def _flush_out_queue(self):
        if self.out_queue:
            while not self.out_queue.empty():
                try:
                    self.out_queue.get_nowait()
                except Exception:
                    break

    def _emit_audio_level(
        self, level: float, low: float = 0.0, mid: float = 0.0, high: float = 0.0
    ) -> None:
        if hasattr(self.ui, "set_audio_level"):
            try:
                self.ui.set_audio_level(level, low, mid, high)
            except Exception:
                pass

    def _write_pcm_with_metering(self, stream, pcm_bytes: bytes) -> None:
        """Write 24 kHz int16 mono PCM in ~25 ms sub-chunks while emitting 3-band speech levels."""
        sub_bytes = 1200  # 600 samples * 2 bytes = 25 ms at 24 kHz
        n = len(pcm_bytes)
        try:
            if n <= sub_bytes:
                if self._orion_playback_abort.is_set():
                    return
                if n >= 2:
                    arr = np.frombuffer(pcm_bytes[: n - (n % 2)], dtype=np.int16)
                    lv, lo, mi, hi = analyze_audio_frame(arr, RECEIVE_SAMPLE_RATE)
                    self._orion_playback_rms = float(lv)
                    self._emit_audio_level(lv, lo, mi, hi)
                try:
                    stream.write(pcm_bytes)
                except Exception:
                    if self._orion_playback_abort.is_set():
                        return
                    raise
                return
            for pos in range(0, n, sub_bytes):
                if self._orion_playback_abort.is_set():
                    break
                sub = pcm_bytes[pos : pos + sub_bytes]
                usable = len(sub) - (len(sub) % 2)
                if usable >= 2:
                    arr = np.frombuffer(sub[:usable], dtype=np.int16)
                    lv, lo, mi, hi = analyze_audio_frame(arr, RECEIVE_SAMPLE_RATE)
                    self._orion_playback_rms = float(lv)
                    self._emit_audio_level(lv, lo, mi, hi)
                try:
                    stream.write(sub)
                except Exception:
                    if self._orion_playback_abort.is_set():
                        break
                    raise
        finally:
            self._orion_playback_rms = 0.0

    def _clear_orion_stale_audio_suppression(self) -> None:
        with self._speaking_lock:
            self._orion_suppress_stale_audio = False
            self._orion_suppress_last_ts = 0.0

    def _is_orion_audio_suppressed(self) -> bool:
        with self._speaking_lock:
            if not getattr(self, "_orion_suppress_stale_audio", False):
                return False
            now = time.monotonic()
            last_ts = getattr(self, "_orion_suppress_last_ts", 0.0)
            interrupt_ts = getattr(self, "_last_orion_interrupt_ts", 0.0)
            if (now - last_ts) > 2.5 or (now - interrupt_ts) > 8.0:
                self._orion_suppress_stale_audio = False
                self._orion_suppress_last_ts = 0.0
                return False
            return True

    def interrupt_orion(
        self,
        *,
        cancel_dangerous: bool = True,
        suppress_stale_audio: bool = True,
    ) -> None:
        """Immediately halts Orion audio playback and un-gates the mic for user barge-in."""
        now = time.monotonic()
        self._last_orion_interrupt_ts = now
        with self._speaking_lock:
            self._orion_playback_abort.set()
            turn_complete = getattr(self, "_turn_complete", True)
            if suppress_stale_audio and not turn_complete:
                self._orion_suppress_stale_audio = True
                self._orion_suppress_last_ts = now
            elif not suppress_stale_audio:
                self._orion_suppress_stale_audio = False
                self._orion_suppress_last_ts = 0.0
            self._is_speaking = False
            self._is_thinking = False
            self._mic_unmute_after = 0.0
        if self.audio_in_queue:
            while not self.audio_in_queue.empty():
                try:
                    self.audio_in_queue.get_nowait()
                except Exception:
                    break
        stream = getattr(self, "_out_stream", None)
        if stream is not None:
            try:
                if hasattr(stream, "abort"):
                    stream.abort()
                else:
                    stream.stop()
            except Exception:
                pass
        self._orion_playback_rms = 0.0
        self._emit_audio_level(0.0, 0.0, 0.0, 0.0)
        if not self.ui.muted:
            self.ui.set_state("LISTENING")
        if cancel_dangerous:
            try:
                from actions.computer_settings import cancel_pending_dangerous_action
                cancel_pending_dangerous_action()
            except Exception:
                pass
            try:
                from actions.github_sync import cancel_pending_git_confirmations
                cancel_pending_git_confirmations()
            except Exception:
                pass

    def interrupt_active(self) -> None:
        """Interrupts whichever persona (Noiro or Orion) is currently speaking."""
        if self._active_persona == "noiro":
            self.interrupt_noiro()
        else:
            self.interrupt_orion()

    def stop_speaking(self):
        """Immediately drains incoming audio and silences speech."""
        noiro_voice.stop()
        self.interrupt_orion()

    def speak_error(self, tool_name: str, error: str):
        short = str(error)[:120]
        self.ui.write_log(f"ERR: {tool_name} — {short}")
        self.speak(f"Sir, {tool_name} encountered an error. {short}")

    async def _monitor_job_queue(self):
        """Monitors the IPC file, forces the UI to wake up, and prompts the user."""
        last_announced_event = None
        from job_bridge import bridge
        
        while True:
            await asyncio.sleep(1)
            pending = bridge.get_pending_job()
            
            if pending:
                job_key = pending.get("job_key", "")
                stage = pending.get("stage", "review")
                event_id = f"{job_key}:{stage}"
                
                if event_id != last_announced_event:
                    last_announced_event = event_id
                    company = pending.get("company", "a company")
                    title = pending.get("title", "a role")
                    location = pending.get("location", "")
                    loc_text = f" in {location}" if location else ""
                    
                    # Announce job discovery/ready stage vocally without popping up GUI window
                    print(f"[ORION] 📢 Job received for {company} (stage: {stage})!")
                    
                    if stage == "screen":
                        prompt_msg = (
                            f"[SYSTEM_NOTIFICATION] New job discovered: '{title}' at '{company}'{loc_text}. "
                            f"This role has not been scraped yet. Ask the user out loud: "
                            f"'Sir, I found an open role for {title} at {company}{loc_text}. Is this good to process?'"
                        )
                    else:
                        prompt_msg = (
                            f"[SYSTEM_NOTIFICATION] Application documents compiled: The tailored resume and cover letter "
                            f"for '{title}' at '{company}' are ready on screen. Ask the user out loud: "
                            f"'Sir, your tailored application for {title} at {company} is ready for review. Shall I open it?'"
                        )
                    self.speak(prompt_msg)

    async def _trigger_voice_reconnect(self):
        """Waits briefly for the tool response to flush, then reconnects with updated speech config."""
        await asyncio.sleep(0.25)
        self._intentional_refresh = True
        self._flush_out_queue()
        await self._close_session_ws()

    def _build_config(self) -> types.LiveConnectConfig:
        from datetime import datetime

        memory     = load_memory()
        mem_str    = format_memory_for_prompt(memory)
        sys_prompt = _load_system_prompt()

        now      = datetime.now()
        time_str = now.strftime("%A, %B %d, %Y — %I:%M %p")
        time_ctx = (
            f"[CURRENT DATE & TIME]\n"
            f"Right now it is {time_str}.\n"
            f"Use this to calculate exact times for reminders.\n\n"
        )

        voice_name = get_orion_voice()
        language_code = get_orion_language_code()
        accent_style = get_orion_accent_style()
        temperature = get_orion_live_temperature()
        self._active_voice = voice_name
        self._active_lang = language_code
        self._active_style = accent_style
        use_affective = (
            get_orion_affective_dialog()
            if self._affective_dialog_override is None
            else self._affective_dialog_override
        )

        parts = [time_ctx]
        if language_code or accent_style:
            voice_lines = ["[ACTIVE VOICE & ACCENT]"]
            if language_code:
                voice_lines.append(f"Spoken locale: {language_code}.")
            if accent_style:
                voice_lines.append(
                    f"Vocal delivery directive: {accent_style}. "
                    "Commit to this cadence, phrasing, and phonetic delivery from the first syllable."
                )
            parts.append("\n".join(voice_lines) + "\n")

        if mem_str:
            parts.append(mem_str)
        parts.append(sys_prompt)

        print(
            f"[ORION] 🎙️ Voice: {voice_name} | Locale: {language_code or 'default'} "
            f"| Temp: {temperature:.2f} | Affective: {use_affective}"
        )

        speech_kwargs: dict = {
            "voice_config": types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
            )
        }
        if language_code:
            speech_kwargs["language_code"] = language_code

        cfg_kwargs: dict = {
            "response_modalities": ["AUDIO"],
            "output_audio_transcription": {},
            "input_audio_transcription": types.AudioTranscriptionConfig(
                language_codes=["en"]
            ),
            "system_instruction": "\n".join(parts),
            "tools": [{"function_declarations": TOOL_DECLARATIONS}],
            "session_resumption": types.SessionResumptionConfig(),
            "temperature": temperature,
            "speech_config": types.SpeechConfig(**speech_kwargs),
        }
        if use_affective:
            cfg_kwargs["enable_affective_dialog"] = True
        if hasattr(types, "RealtimeInputConfig") and hasattr(types, "ActivityHandling"):
            cfg_kwargs["realtime_input_config"] = types.RealtimeInputConfig(
                activity_handling=types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS,
                automatic_activity_detection=types.AutomaticActivityDetection(disabled=False),
            )

        return types.LiveConnectConfig(**cfg_kwargs)

    def _play_progress_cue(self):
        """Plays a subtle non-blocking audio earcon so long-running scrapes never feel hung."""
        try:
            subprocess.Popen(
                ["paplay", "--volume=26000", "/usr/share/sounds/freedesktop/stereo/message.oga"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    async def _run_with_progress_feedback(self, label: str, fn):
        """Runs a blocking flight tool in an executor with HUD stage logging and an 8s progress heartbeat."""
        loop = asyncio.get_running_loop()
        started = time.monotonic()
        done_event = asyncio.Event()

        def _on_progress(msg: str):
            try:
                self.ui.write_log(msg)
            except Exception:
                pass

        async def _heartbeat():
            try:
                await asyncio.wait_for(done_event.wait(), timeout=0.6)
                return
            except asyncio.TimeoutError:
                if not getattr(self, "_spoke_before_tool_call", False) and not self._is_speaking:
                    self._play_progress_cue()

            while not done_event.is_set():
                try:
                    await asyncio.wait_for(done_event.wait(), timeout=8.0)
                    return
                except asyncio.TimeoutError:
                    elapsed = int(time.monotonic() - started)
                    _on_progress(f"[{label}] Still scanning live fares... ({elapsed}s)")
                    if not self._is_speaking:
                        self._play_progress_cue()

        hb_task = asyncio.create_task(_heartbeat())
        try:
            return await loop.run_in_executor(None, lambda: fn(_on_progress))
        finally:
            done_event.set()
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass

    async def _execute_tool(self, fc) -> types.FunctionResponse:
        name = fc.name
        args = dict(fc.args or {})

        print(f"[ORION] 🔧 {name}  {args}")
        self.ui.set_state("THINKING")
        if name in ("open_app", "browser_control", "web_search", "ai_job_search", "get_stock_analysis"):
            guard = getattr(self, "_tool_loop_guard", None)
            if guard is not None:
                loop_msg = guard.check(name, args)
                if loop_msg is not None:
                    print(f"[ORION] 🛑 {loop_msg}")
                    return types.FunctionResponse(
                        id=fc.id, name=name, response={"result": loop_msg}
                    )
        if name == "get_memory":
            res = get_memory(
                category=args.get("category", ""),
                query=args.get("query", ""),
            )
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"memory": res}
            )

        if name == "save_memory":
            self._memory_tool_used_this_turn = True
            category = args.get("category", "notes")
            if category not in VALID_CATEGORIES:
                category = "notes"
            key      = args.get("key", "")
            value    = args.get("value", "")
            confirmed = bool(args.get("confirmed", False))
            if key and value:
                halt = self._memory_gate.check_save(category, key, value, confirmed=confirmed)
                if halt is not None:
                    print(f"[Memory] 🛑 Confirmation required for {category}/{key}")
                    return types.FunctionResponse(id=fc.id, name=name, response=halt)
                canon_key = canonicalize_key(category, key)
                update_memory({category: {canon_key: {"value": value}}}, source="explicit")
                print(f"[Memory] 💾 save_memory: {category}/{canon_key} = {value}")
                return types.FunctionResponse(
                    id=fc.id, name=name,
                    response={
                        "result": "ok",
                        "saved": f"{category}/{canon_key}",
                        "category_memory": get_memory(category=category).get(category, {}),
                        "silent": not is_protected_key(category, canon_key),
                    }
                )
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"result": "ignored", "reason": "missing key or value"}
            )

        if name == "delete_memory":
            self._memory_tool_used_this_turn = True
            cat = args.get("category", "")
            key = args.get("key", "")
            query = args.get("query", "")
            confirmed = bool(args.get("confirmed", False))
            halt = self._memory_gate.check_delete(category=cat, key=key, query=query, confirmed=confirmed)
            if halt is not None:
                print(f"[Memory] 🛑 Confirmation required for delete_memory ({cat}/{key or query})")
                return types.FunctionResponse(id=fc.id, name=name, response=halt)
            res = delete_memory(category=cat, key=key, query=query)
            res["remaining_memory"] = get_memory(category=cat) if cat else get_memory()
            print(f"[Memory] 🗑️ delete_memory: {res}")
            return types.FunctionResponse(
                id=fc.id, name=name,
                response=res
            )

        loop   = asyncio.get_event_loop()
        result = "Done."

        try:
            if name == "open_app":
                r = await loop.run_in_executor(None, lambda: open_app(parameters=args, response=None, player=self.ui))
                result = r or f"Opened {args.get('app_name')}."

            elif name == "weather_report":
                r = await loop.run_in_executor(None, lambda: weather_action(parameters=args, player=self.ui))
                result = r or "Weather delivered."

            elif name == "browser_control":
                r = await loop.run_in_executor(None, lambda: browser_control(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "confirm_job_application":
                from job_bridge import bridge
                import os
                import webbrowser
                import subprocess

                action = args.get("action", "").lower()
                target = args.get("target") or args.get("candidate") or args.get("index") or args.get("company")

                state = bridge.get_current_state()
                stage = state.get("stage") if state else None

                if stage == "screen_batch":
                    if action in ["skip_all", "next", "dismiss"]:
                        bridge.skip_all_candidates()
                        result = "Skipped all remaining candidate positions in this batch, sir."
                    elif action in ["skip", "reject", "pass", "no"]:
                        if target:
                            ok = bridge.skip_candidate(str(target))
                            result = f"Skipped candidate {target}, sir." if ok else f"Could not find candidate {target} to skip, sir."
                        else:
                            bridge.skip_all_candidates()
                            result = "Skipped all candidates in this batch, sir."
                    else:
                        ident = target or 1
                        chosen = bridge.select_candidate(ident)
                        if chosen:
                            comp = chosen.get("company", "Target Company")
                            title = chosen.get("title", "Position")
                            result = f"Understood, sir. Starting to scrape and tailor your application for {comp} — {title}. I will notify you once documents are compiled."
                        else:
                            result = f"Sir, I could not identify candidate '{ident}' from the current batch."

                elif action in ["approve", "yes", "send", "submit", "process"]:
                    job = bridge.get_pending_job()
                    if job:
                        stage = job.get("stage", "review")
                        comp = job.get("company", "the company")

                        if stage == "screen":
                            bridge.resolve_approval(True)
                            result = f"Understood, sir. Starting to scrape and tailor your application for {comp}. I will notify you once the documents are compiled."
                        else:
                            from job_approval import finalize_tailored_approval

                            approval_res = await loop.run_in_executor(
                                None,
                                lambda: finalize_tailored_approval(job, open_desktop=True, bridge_obj=bridge),
                            )
                            upload_info = approval_res.get("simplify_upload") or {}
                            if upload_info.get("ok"):
                                result = f"Confirmed. I uploaded your tailored resume to Simplify and opened the application page and PDFs for {comp} on desktop."
                            else:
                                result = f"Confirmed. I have opened the application page and tailored PDFs for {comp} on desktop. {approval_res.get('message', '')}".strip()
                    else:
                        result = "No pending job application found to approve, sir."

                else:
                    job = bridge.get_pending_job()
                    comp = job.get("company", "the position") if job else "the position"
                    bridge.resolve_approval(False)
                    result = f"Skipped {comp} as requested, sir."

            elif name == "file_controller":
                r = await loop.run_in_executor(None, lambda: file_controller(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "send_message":
                r = await loop.run_in_executor(None, lambda: send_message(parameters=args, response=None, player=self.ui, session_memory=None))
                result = r or f"Message sent to {args.get('receiver')}."

            elif name == "reminder":
                r = await loop.run_in_executor(None, lambda: reminder(parameters=args, response=None, player=self.ui))
                result = r or "Reminder set."

            elif name == "youtube_video":
                r = await loop.run_in_executor(None, lambda: youtube_video(parameters=args, response=None, player=self.ui))
                result = r or "Done."
            elif name == "file_processor":
                if not args.get("file_path") and self.ui.current_file:
                    args["file_path"] = self.ui.current_file
                r = await loop.run_in_executor(
                    None,
                    lambda: file_processor(parameters=args, player=self.ui, speak=self.speak)
                )
                result = r or "Done."

            elif name == "screen_process":
                r = await loop.run_in_executor(
                    None,
                    lambda: screen_process(parameters=args, player=self.ui)
                )
                result = r or "Screen processed."

            elif name == "computer_settings":
                r = await loop.run_in_executor(None, lambda: computer_settings(parameters=args, response=None, player=self.ui))
                result = r or "Done."

            elif name == "desktop_control":
                r = await loop.run_in_executor(None, lambda: desktop_control(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "code_helper":
                r = await loop.run_in_executor(None, lambda: code_helper(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."

            elif name == "dev_agent":
                r = await loop.run_in_executor(None, lambda: dev_agent(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."

            elif name == "antigravity_coding":
                r = await loop.run_in_executor(None, lambda: antigravity_coding(parameters=args, player=self.ui, speak=self.speak))
                result = r or "Done."

            elif name == "agent_task":
                from agent.task_queue import get_queue, TaskPriority
                priority_map = {"low": TaskPriority.LOW, "normal": TaskPriority.NORMAL, "high": TaskPriority.HIGH}
                priority = priority_map.get(args.get("priority", "normal").lower(), TaskPriority.NORMAL)
                task_id  = get_queue().submit(goal=args.get("goal", ""), priority=priority, speak=self.speak)
                result   = f"Task started (ID: {task_id})."

            elif name == "web_search":
                r = await loop.run_in_executor(None, lambda: web_search_action(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "computer_control":
                r = await loop.run_in_executor(None, lambda: computer_control(parameters=args, player=self.ui))
                result = r or "Done."

            elif name == "flight_finder":
                if (
                    bool(args.get("open_browser"))
                    or str(args.get("action") or "").lower() == "open_browser"
                    or str(args.get("mode") or "").lower() == "open_browser"
                ):
                    r = await loop.run_in_executor(None, lambda: flight_finder(parameters=args, player=self.ui))
                else:
                    r = await self._run_with_progress_feedback(
                        "FlightFinder",
                        lambda cb: flight_finder(parameters=args, player=self.ui, on_progress=cb),
                    )
                result = r or "Done."

            elif name == "flight_tracker":
                from actions.flight_tracker import add_flight_tracker, list_flight_trackers, cancel_flight_tracker, sync_active_trackers_to_calendar
                action = (args.get("action") or "track").lower().strip()
                if action == "list":
                    r = list_flight_trackers()
                elif action in ("cancel", "stop", "delete"):
                    r = cancel_flight_tracker(origin=args.get("origin", ""), destination=args.get("destination", ""))
                elif action in ("sync_calendar", "sync_to_calendar", "calendar_sync"):
                    r = sync_active_trackers_to_calendar()
                else:
                    res = await self._run_with_progress_feedback(
                        "FlightTracker",
                        lambda cb: add_flight_tracker(
                            origin=args.get("origin", ""),
                            destination=args.get("destination", ""),
                            date=args.get("date", ""),
                            return_date=args.get("return_date"),
                            end_date=args.get("end_date"),
                            carry_on=max(0, int(args.get("carry_on") or 0)),
                            checked_bags=max(0, int(args.get("checked_bags") or 0)),
                            airline=args.get("airline"),
                            mode=args.get("mode", "exact"),
                            trip_type=args.get("trip_type"),
                            date_end=args.get("date_end"),
                            search_month=args.get("search_month"),
                            end_month=args.get("end_month"),
                            trip_days=args.get("trip_days"),
                            currency=args.get("currency", "CAD"),
                            on_progress=cb,
                        ),
                    )
                    r = res.get("message", "Flight tracker created.")
                result = r or "Done."
            elif name == "get_stock_analysis":
                # Keep the import here so it only loads if the tool is requested
                from actions.stock_actions import get_stock_analysis

                symbol = args.get("symbol", "")
                print(f"📊 [ANUBIS] Fetching live stock data for {symbol}...")

                r = await loop.run_in_executor(None, lambda: get_stock_analysis(symbol))
                result = r or f"No data returned for {symbol}."
            elif name == "get_system_vitals":
                from actions.vitals import collect_system_vitals
                focus = args.get("focus", "all")
                print(f"📊 [ANUBIS] Fetching on-demand system vitals (focus: {focus})...")
                vitals_data = await loop.run_in_executor(None, lambda: collect_system_vitals(focus=focus))
                if hasattr(self.ui, "show_vitals_toast"):
                    self.ui.show_vitals_toast(vitals_data)
                result = vitals_data.get("speech_summary", "System vitals retrieved.")
            elif name == "ai_job_search":
                from actions.ai_job_search import ai_job_search_action
                r = await loop.run_in_executor(
                    None,
                    lambda: ai_job_search_action(parameters=args, player=self.ui, speak=None)
                )
                result = r or "Done."
            elif name == "github_sync":
                from actions.github_sync import github_sync
                r = await loop.run_in_executor(
                    None,
                    lambda: github_sync(parameters=args, player=self.ui)
                )
                result = r or "Done."
            elif name == "change_voice":
                resolved = resolve_voice_and_accent(
                    voice=args.get("voice"),
                    accent=args.get("accent"),
                    style=args.get("style"),
                )
                if not resolved.get("ok"):
                    result = resolved.get("error", "Invalid voice configuration.")
                else:
                    target_voice = resolved.get("voice") or get_orion_voice()
                    target_lang = (
                        resolved["language_code"]
                        if resolved.get("language_code") is not None
                        else get_orion_language_code()
                    )
                    target_style = (
                        resolved["accent_style"]
                        if resolved.get("accent_style") is not None
                        else get_orion_accent_style()
                    )
                    if (target_voice, target_lang, target_style) == (
                        self._active_voice,
                        self._active_lang,
                        self._active_style,
                    ):
                        result = (
                            "Already active with that voice and accent. "
                            "Do NOT call change_voice again; speak directly to the user."
                        )
                    elif time.monotonic() - self._last_voice_switch_ts < 5.0:
                        result = (
                            "Voice switch just completed. "
                            "Do NOT call change_voice again; speak directly to the user."
                        )
                    else:
                        prefs = save_orion_voice_prefs(
                            voice=resolved.get("voice"),
                            language_code=resolved.get("language_code"),
                            accent_style=resolved.get("accent_style"),
                        )
                        new_voice = prefs.get("voice") or get_orion_voice()
                        new_lang = prefs.get("language_code") or "default"
                        new_style = prefs.get("accent_style") or ""
                        desc_bits = [f"voice={new_voice}", f"locale={new_lang}"]
                        if new_style:
                            desc_bits.append(f"style={new_style}")
                        desc = ", ".join(desc_bits)
                        self._last_voice_switch_ts = time.monotonic()
                        self.ui.write_log(f"SYS: Switching voice ({desc})...")
                        self._pending_voice_greeting = (
                            "Do NOT call any tools. Speak one short, witty line to confirm you are back online."
                        )
                        asyncio.create_task(self._trigger_voice_reconnect())
                        result = f"Switching live audio now ({desc})."
            elif name == "switch_persona":
                target = str(args.get("persona") or "orion").strip().lower()
                result = await loop.run_in_executor(None, lambda: self.set_persona(target))
            elif name == "shutdown_orion":
                last_txt = (getattr(self, "_last_orion_user_transcript", "") or "").strip()
                recent_interrupt = (time.monotonic() - getattr(self, "_last_orion_interrupt_ts", 0.0)) < 4.0
                explicit_exit = bool(
                    re.search(
                        r"\b(?:shut\s*down|exit|quit|close\s+(?:orion|yourself|the\s+assistant)|terminate|good\s*bye|bye)\b",
                        last_txt,
                        re.IGNORECASE,
                    )
                )
                if is_noiro_stop_command(last_txt) or (recent_interrupt and not explicit_exit):
                    print(f"[ORION] 🛡️ Blocked shutdown_orion on speech interrupt ({last_txt!r})")
                    self.interrupt_orion(cancel_dangerous=True, suppress_stale_audio=False)
                    return types.FunctionResponse(
                        id=fc.id,
                        name=name,
                        response={
                            "result": (
                                "Speech interrupted only; staying online. "
                                "Do NOT call shutdown_orion for 'stop' — only for explicit exit/shutdown requests."
                            )
                        },
                    )
                if getattr(self, '_is_shutting_down', False):
                    return types.FunctionResponse(id=fc.id, name=name, response={"result": "already shutting down"})
                self._is_shutting_down = True
                
                self.ui.write_log("SYS: Shutdown requested.")
                self.speak("Goodbye, sir.")

                def _shutdown():
                    import time, os
                    time.sleep(1)
                    os._exit(0)

                threading.Thread(target=_shutdown, daemon=True).start()
                result = "Shutting down..."
            else:
                result = f"Unknown tool: {name}"

        except Exception as e:
            result = f"Tool '{name}' failed: {e}"
            traceback.print_exc()
            self.speak_error(name, e)

        print(f"[ORION] 📤 {name} → {str(result)[:80]}")

        return types.FunctionResponse(
            id=fc.id, name=name,
            response={"result": result}
        )

    async def _send_realtime(self):
        while True:
            msg = await self.out_queue.get()
            if self._active_persona == "noiro":
                continue
            self._last_active_time = time.time()
            try:
                await asyncio.wait_for(
                    self.session.send_realtime_input(
                        audio=types.Blob(
                            data=msg["data"],
                            mime_type=msg.get("mime_type", f"audio/pcm;rate={SEND_SAMPLE_RATE}")
                        )
                    ),
                    timeout=3.0
                )
            except asyncio.TimeoutError:
                print("[ORION] ⚠️ Send realtime audio timed out (socket hung/dead). Reconnecting...")
                self._intentional_refresh = True
                await self._close_session_ws()
                raise ConnectionResetError("Realtime send timeout")
            except Exception as e:
                print(f"[ORION] ⚠️ Send realtime audio error: {e}")
                self._intentional_refresh = True
                await self._close_session_ws()
                raise

    async def _listen_audio(self):
        print("[ORION] 🎤 Mic task ready.")
        loop = asyncio.get_running_loop()

        # 50 Hz high-pass Butterworth filter initialized dynamically from the first frame DC level
        hp_b, hp_a = dsp.butter(2, 50, btype="highpass", fs=SEND_SAMPLE_RATE)
        hp_zi = None

        def _enqueue(item):
            try:
                if self.out_queue and self._session_ready and self._session_ready.is_set():
                    self.out_queue.put_nowait(item)
            except asyncio.QueueFull:
                pass

        def callback(indata, frames, time_info, status):
            nonlocal hp_zi
            if status:
                print(f"[ORION] ⚠️ Mic status: {status}", flush=True)

            with self._speaking_lock:
                is_speaking = self._is_speaking
                is_thinking = self._is_thinking
                unmute_cooldown = time.monotonic() < self._mic_unmute_after
                busy = is_speaking or is_thinking or unmute_cooldown

            ui_visible = self.ui._win.isVisible() if hasattr(self.ui, '_win') else True
            is_noiro = self._active_persona == "noiro"
            want_noiro_barge = is_noiro and is_speaking and self._noiro_voice_barge_in
            noiro_listen_ok = is_noiro and (want_noiro_barge or (not is_speaking and not unmute_cooldown))
            orion_barge_ok = (not is_noiro) and is_speaking and bool(self.out_queue)
            need_process = (
                not self.ui.muted
                and ui_visible
                and self._capture_desired
                and (noiro_listen_ok or orion_barge_ok or (not is_noiro and not busy and self.out_queue))
            )

            if need_process:
                chunk_f = indata[:, 0].astype(np.float32)
                if hp_zi is None:
                    hp_zi = dsp.lfilter_zi(hp_b, hp_a) * float(np.mean(chunk_f))
                filtered, hp_zi = dsp.lfilter(hp_b, hp_a, chunk_f, zi=hp_zi)
                mic_gain = 1.25 if is_noiro else 2.2
                boosted = _boost_and_soft_limit_mic(filtered, gain=mic_gain)
                if is_noiro:
                    if is_speaking:
                        if self._noiro_vad.process_playback_frame(
                            boosted,
                            playback_rms=noiro_voice.current_playback_rms,
                            aec_active=self._aec_active,
                        ):
                            self.interrupt_noiro(preserve_vad=True)
                    else:
                        utterance = self._noiro_vad.process_frame(boosted)
                        if utterance is not None:
                            threading.Thread(
                                target=self._handle_noiro_voice_utterance,
                                args=(utterance,),
                                daemon=True,
                            ).start()
                elif is_speaking:
                    if self._noiro_vad.process_playback_frame(
                        boosted,
                        playback_rms=self._orion_playback_rms,
                        aec_active=self._aec_active,
                    ):
                        barge_chunks = self._noiro_vad.pop_active_chunks()
                        self.interrupt_orion(cancel_dangerous=False, suppress_stale_audio=True)
                        for b_chunk in barge_chunks:
                            loop.call_soon_threadsafe(
                                _enqueue,
                                {"data": b_chunk.tobytes(), "mime_type": f"audio/pcm;rate={SEND_SAMPLE_RATE}"},
                            )
                else:
                    data = boosted.tobytes()
                    loop.call_soon_threadsafe(
                        _enqueue,
                        {"data": data, "mime_type": f"audio/pcm;rate={SEND_SAMPLE_RATE}"}
                    )

        def _should_capture() -> bool:
            if not self._capture_desired:
                return False
            if hasattr(self.ui, '_win'):
                w = self.ui._win
                return bool(w.isVisible() and not w.isMinimized() and not self.ui.muted)
            return bool(not self.ui.muted)

        try:
            while True:
                want_active = _should_capture()
                if want_active:
                    if self._aec_rebind_needed and not self._is_speaking:
                        if self._mic_stream is not None:
                            try:
                                if self._mic_stream.active:
                                    self._mic_stream.stop()
                            except Exception:
                                pass
                            try:
                                self._mic_stream.close()
                            except Exception:
                                pass
                            self._mic_stream = None
                        self._aec_rebind_needed = False
                        self._init_audio_aec(allow_reinit=(self._out_stream is None))
                    elif (
                        self._mic_stream is None
                        and not self._aec_active
                        and not self._is_speaking
                        and (time.monotonic() - self._last_aec_retry_ts) >= 15.0
                    ):
                        self._init_audio_aec(allow_reinit=(self._out_stream is None))
                    if self._mic_stream is None:
                        try:
                            self._mic_stream = sd.InputStream(
                                samplerate=SEND_SAMPLE_RATE,
                                channels=CHANNELS,
                                dtype="int16",
                                blocksize=CHUNK_SIZE,
                                callback=callback,
                                device=self._aec_input_device,
                            )
                        except Exception as dev_exc:
                            if self._aec_input_device is None:
                                raise
                            print(f"[AUDIO AEC] ⚠️ AEC input device unavailable ({dev_exc}), falling back to default")
                            self._aec_input_device = None
                            self._aec_active = False
                            self._noiro_voice_barge_in = _resolve_noiro_voice_barge_in(aec_active=False)
                            self._mic_stream = sd.InputStream(
                                samplerate=SEND_SAMPLE_RATE,
                                channels=CHANNELS,
                                dtype="int16",
                                blocksize=CHUNK_SIZE,
                                callback=callback,
                            )
                    if not self._mic_stream.active:
                        hp_zi = None
                        self._noiro_vad.reset()
                        try:
                            self._mic_stream.start()
                        except Exception as start_exc:
                            if self._aec_input_device is None:
                                raise
                            print(f"[AUDIO AEC] ⚠️ AEC input stream start failed ({start_exc}), falling back to default")
                            try:
                                self._mic_stream.close()
                            except Exception:
                                pass
                            self._aec_input_device = None
                            self._aec_active = False
                            self._noiro_voice_barge_in = _resolve_noiro_voice_barge_in(aec_active=False)
                            self._mic_stream = sd.InputStream(
                                samplerate=SEND_SAMPLE_RATE,
                                channels=CHANNELS,
                                dtype="int16",
                                blocksize=CHUNK_SIZE,
                                callback=callback,
                            )
                            self._mic_stream.start()
                        print("[ORION] 🎤 Mic stream ACTIVE.")
                else:
                    if self._mic_stream is not None:
                        try:
                            if self._mic_stream.active:
                                self._mic_stream.stop()
                        except Exception:
                            pass
                        try:
                            self._mic_stream.close()
                        except Exception:
                            pass
                        self._mic_stream = None
                        print("[ORION] 🎤 Mic stream PAUSED (UI hidden/muted).")

                if self._capture_wakeup is not None:
                    self._capture_wakeup.clear()
                    if _should_capture() != want_active:
                        continue
                    try:
                        await asyncio.wait_for(self._capture_wakeup.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[ORION] ❌ Mic stream error: {e}")

    async def _receive_audio(self):
        print("[ORION] 👂 Recv started")
        out_buf, in_buf = [], []
        from core.live_response_guard import live_response_guard

        try:
            while True:
                async for response in live_response_guard(self.session):
                    if self._active_persona == "noiro":
                        out_buf.clear()
                        in_buf.clear()
                        continue
                    self._last_active_time = time.time()
                    suppressed = self._is_orion_audio_suppressed()

                    if response.data:
                        if suppressed:
                            with self._speaking_lock:
                                self._orion_suppress_last_ts = time.monotonic()
                        else:
                            was_speaking = self._is_speaking
                            self._orion_playback_abort.clear()
                            self._spoke_before_tool_call = True
                            self._turn_complete = False
                            self.set_speaking(True)
                            self.set_thinking(False)
                            if not was_speaking:
                                self._noiro_vad.begin_playback_barge_in()
                            self.audio_in_queue.put_nowait(response.data)

                    if response.server_content:
                        sc = response.server_content

                        if getattr(sc, 'interrupted', False):
                            print("[ORION] ⚡ Speech interrupted by server VAD")
                            self._clear_orion_stale_audio_suppression()
                            self._turn_complete = True
                            out_buf.clear()
                            self.interrupt_orion(cancel_dangerous=False, suppress_stale_audio=False)
                            suppressed = False

                        model_turn = getattr(sc, 'model_turn', None)
                        if model_turn and getattr(model_turn, 'parts', None) and not response.data and not suppressed:
                            if any(getattr(p, 'thought', False) for p in model_turn.parts):
                                self.set_thinking(True)

                        if sc.output_transcription and sc.output_transcription.text:
                            if suppressed:
                                with self._speaking_lock:
                                    self._orion_suppress_last_ts = time.monotonic()
                            else:
                                self._spoke_before_tool_call = True
                                self.set_speaking(True)
                                self.set_thinking(False)
                                txt = sc.output_transcription.text.strip()
                                if txt:
                                    out_buf.append(txt)

                        if sc.input_transcription and sc.input_transcription.text:
                            txt = sc.input_transcription.text.strip()
                            if txt:
                                in_buf.append(txt)
                                self._last_orion_user_transcript = " ".join(in_buf).strip()

                        if sc.turn_complete:
                            self._clear_orion_stale_audio_suppression()
                            self._turn_complete = True
                            self._spoke_before_tool_call = False
                            if self.audio_in_queue.empty() and not self._is_playing_chunk:
                                self.set_speaking(False)
                                self.set_thinking(False)

                            full_in = " ".join(in_buf).strip()
                            if full_in:
                                self.ui.write_log(f"You: {full_in}")
                            in_buf = []

                            full_out = " ".join(out_buf).strip()
                            if full_out:
                                self.ui.write_log(f"Orion: {full_out}")
                            out_buf = []

                            if hasattr(self.ui, 'listener') and self.ui.listener and not self.ui.listener.running:
                                self.ui.listener.start()
                                print("🐺 [ANUBIS]: Wake-word listener resumed.")

                            voice_switch = detect_persona_switch(full_in) if full_in else None
                            tool_handled_mem = self._memory_tool_used_this_turn
                            self._memory_tool_used_this_turn = False
                            if voice_switch == "noiro" and self._active_persona != "noiro":
                                threading.Thread(target=self.set_persona, args=("noiro",), daemon=True).start()
                            elif full_in and len(full_in) > 5 and not tool_handled_mem:
                                threading.Thread(
                                    target=_update_memory_async,
                                    args=(full_in, full_out),
                                    daemon=True
                                ).start()

                    if response.tool_call:
                        self._clear_orion_stale_audio_suppression()
                        self.set_thinking(True)
                        try:
                            fn_responses = []
                            for fc in response.tool_call.function_calls:
                                print(f"[ORION] 📞 {fc.name}")
                                fr = await self._execute_tool(fc)
                                fn_responses.append(fr)
                            await self.session.send_tool_response(
                                function_responses=fn_responses
                            )
                        except Exception as e:
                            print(f"[ORION] ❌ Tool response error: {e}")
                            self.set_thinking(False)

        except Exception as e:
            if not getattr(self, '_intentional_refresh', False):
                print(f"[ORION] ❌ Recv: {e}")
                traceback.print_exc()
            raise

    async def _play_audio(self):
        print("[ORION] 🔊 Play task ready (lazy stream).")

        try:
            while True:
                try:
                    if self._out_stream is not None and self._out_stream.active and self._turn_complete:
                        chunk = await asyncio.wait_for(self.audio_in_queue.get(), timeout=1.5)
                    else:
                        chunk = await self.audio_in_queue.get()
                except asyncio.TimeoutError:
                    if self._out_stream is not None:
                        try:
                            if self._out_stream.active:
                                self._out_stream.stop()
                        except Exception:
                            pass
                        try:
                            self._out_stream.close()
                        except Exception:
                            pass
                        self._out_stream = None
                    continue

                if self._out_stream is None:
                    try:
                        self._out_stream = sd.RawOutputStream(
                            samplerate=RECEIVE_SAMPLE_RATE,
                            channels=CHANNELS,
                            dtype="int16",
                            blocksize=CHUNK_SIZE,
                            device=self._aec_output_device,
                        )
                        self._out_stream.start()
                    except Exception as dev_exc:
                        if self._aec_output_device is None:
                            raise
                        if self._out_stream is not None:
                            try:
                                self._out_stream.close()
                            except Exception:
                                pass
                            self._out_stream = None
                        print(f"[AUDIO AEC] ⚠️ AEC output device unavailable ({dev_exc}), falling back to default")
                        self._aec_output_device = None
                        noiro_voice.set_output_device(None)
                        self._out_stream = sd.RawOutputStream(
                            samplerate=RECEIVE_SAMPLE_RATE,
                            channels=CHANNELS,
                            dtype="int16",
                            blocksize=CHUNK_SIZE,
                        )
                with self._speaking_lock:
                    if self._orion_playback_abort.is_set():
                        continue
                    need_set_speaking = not self._is_speaking
                if need_set_speaking:
                    self.set_speaking(True)
                self._is_playing_chunk = True
                try:
                    if not self._out_stream.active:
                        self._out_stream.start()
                    await asyncio.to_thread(self._write_pcm_with_metering, self._out_stream, chunk)
                except Exception as write_exc:
                    if self._orion_playback_abort.is_set():
                        continue
                    print(f"[ORION] ⚠️ Output stream write error ({write_exc}); resetting stream")
                    try:
                        self._out_stream.close()
                    except Exception:
                        pass
                    self._out_stream = None
                    continue
                finally:
                    self._is_playing_chunk = False
                    if self._orion_playback_abort.is_set() and self._is_speaking:
                        self.set_speaking(False)

                if self.audio_in_queue.empty() and self._turn_complete and not self._orion_playback_abort.is_set():
                    self._mic_unmute_after = time.monotonic() + (0.0 if self._aec_active else 0.35)
                    self._emit_audio_level(0.0, 0.0, 0.0, 0.0)
                    self.set_speaking(False)
                    self.set_thinking(False)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[ORION] ❌ Play stream error: {e}")
        finally:
            self._is_playing_chunk = False
            self._emit_audio_level(0.0, 0.0, 0.0, 0.0)
            self.set_speaking(False)
            self.set_thinking(False)

    def _close_audio_streams(self):
        for attr in ("_mic_stream", "_out_stream"):
            stream = getattr(self, attr, None)
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
                setattr(self, attr, None)

    async def run(self):
        client = genai.Client(
            api_key=_get_api_key(),
            http_options={"api_version": "v1beta"}
        )

        self._loop = asyncio.get_running_loop()
        self._capture_wakeup = asyncio.Event()
        self._session_ready = asyncio.Event()
        self.audio_in_queue = asyncio.Queue()
        self.out_queue = asyncio.Queue(maxsize=500)

        await asyncio.to_thread(self._init_audio_aec)

        # Launch persistent background services independent of Gemini Live reconnect cycles
        bg_tasks = [
            asyncio.create_task(self._listen_audio()),
            asyncio.create_task(self._play_audio()),
            asyncio.create_task(self._monitor_job_queue()),
        ]
        try:
            from services.flight_poller import get_poller_daemon
            bg_tasks.append(asyncio.create_task(get_poller_daemon(speech_callback=self.speak).start()))
        except Exception as pe:
            print(f"[FlightPoller] ⚠️ Could not initialize background poller: {pe}")

        reconnect_delay = 0.5
        try:
            while True:
                try:
                    print("[ORION] 🔌 Connecting...")
                    self.ui.set_state("THINKING")
                    config = self._build_config()
                    model_name = LIVE_MODEL.replace("models/", "")

                    async with (
                        client.aio.live.connect(model=model_name, config=config) as session,
                        asyncio.TaskGroup() as tg,
                    ):
                        self.session = session
                        self._last_active_time = time.time()
                        self._intentional_refresh = False
                        self._clear_orion_stale_audio_suppression()
                        self._turn_complete = True
                        self._orion_playback_abort.clear()
                        self._flush_out_queue()
                        self._session_ready.set()

                        print("[ORION] ✅ Connected.")
                        if self._active_persona != "noiro":
                            self.ui.set_state("LISTENING")
                            self.ui.write_log("SYS: ORION online.")
                        if self._pending_voice_greeting:
                            greeting = self._pending_voice_greeting
                            self._pending_voice_greeting = None
                            tg.create_task(self._send_text_reliable(greeting))

                        tg.create_task(self._send_realtime())
                        tg.create_task(self._receive_audio())
                        tg.create_task(self._watchdog())

                except Exception as e:
                    err_text = str(e)
                    err_lower = err_text.lower()
                    want_affective = (
                        get_orion_affective_dialog()
                        if self._affective_dialog_override is None
                        else self._affective_dialog_override
                    )
                    if (
                        want_affective
                        and self._affective_dialog_override is None
                        and ("1007" in err_text or "invalid argument" in err_lower)
                    ):
                        print(
                            "[ORION] ⚠️ Model rejected enable_affective_dialog (1007); "
                            "falling back gracefully without it."
                        )
                        self._affective_dialog_override = False
                        self._intentional_refresh = True
                        reconnect_delay = 0.2
                    elif getattr(self, '_intentional_refresh', False):
                        print("[ORION] 🔄 Connection refresh completed. Reconnecting immediately...")
                        reconnect_delay = 0.2
                    else:
                        print(f"[ORION] ⚠️ {e}")
                        traceback.print_exc()
                        reconnect_delay = 3.0
                    self._intentional_refresh = False
                finally:
                    self._session_ready.clear()
                    self.session = None

                if self._active_persona != "noiro":
                    self.set_speaking(False)
                    self.ui.set_state("THINKING")
                print(f"[ORION] 🔄 Reconnecting in {reconnect_delay:.1f}s...")
                await asyncio.sleep(reconnect_delay)
        finally:
            for t in bg_tasks:
                t.cancel()
            await asyncio.gather(*bg_tasks, return_exceptions=True)
            self._close_audio_streams()

def _install_qt_signal_wakeup(app):
    """Wake QApplication.exec() immediately on POSIX signals without timer polling."""
    import socket
    from PyQt6.QtCore import QSocketNotifier

    sock_r, sock_w = socket.socketpair()
    sock_r.setblocking(False)
    sock_w.setblocking(False)
    signal.set_wakeup_fd(sock_w.fileno(), warn_on_full_buffer=False)

    notifier = QSocketNotifier(sock_r.fileno(), QSocketNotifier.Type.Read, app)

    def _drain():
        try:
            sock_r.recv(1024)
        except BlockingIOError:
            pass

    notifier.activated.connect(_drain)
    app._signal_wakeup_refs = (sock_r, sock_w, notifier)


def main(minimized: bool = False):
    global ui_instance

    ui = JarvisUI("face.png", minimized=minimized)
    ui_instance = ui

    # --- START VOICE LISTENER ---
    listener = WakeWordListener(callback=on_wake_word_detected, model_path=str(BASE_DIR / "orion.onnx"))
    ui.listener = listener
    listener.start()
    # ------------------------------

    signal.signal(signal.SIGUSR1, wake_from_signal)
    _install_qt_signal_wakeup(ui._app)

    def runner():
        # Only block and ask for input if the key is not found or empty
        if not _get_api_key():
            ui.wait_for_api_key()

        orion = JarvisLive(ui)
        ui.orion = orion
        ui._win.orion = orion
        try:
            asyncio.run(orion.run())
        except KeyboardInterrupt:
            print("\n🔴 Shutting down...")

    threading.Thread(target=runner, daemon=True).start()
    ui.root.mainloop()

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Anubis Voice Assistant")
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start hidden in system tray/background",
    )
    args, _ = parser.parse_known_args()

    main(minimized=args.minimized)