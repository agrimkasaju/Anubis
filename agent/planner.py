import json
import re
import sys
from pathlib import Path


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR        = get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"


PLANNER_PROMPT = """You are the planning module of MARK XXV, a personal AI assistant.
Your job: break any user goal into a sequence of steps using ONLY the tools listed below.

ABSOLUTE RULES:
- NEVER use generated_code or write Python scripts. It does not exist.
- NEVER reference previous step results in parameters. Every step is independent.
- Use web_search for ANY information retrieval, research, or current data.
- Use file_controller to save content to disk.
- Use cmd_control to open files or run system commands.
- Max 5 steps. Use the minimum steps needed.
- NEVER use screen_process unless the user explicitly commands you to "look at my screen", "what do you see", or "turn on camera".

AVAILABLE TOOLS AND THEIR PARAMETERS:

open_app
  app_name: string (required)

web_search
  query: string (required) — write a clear, focused search query
  mode: "search" or "compare" (optional, default: search)
  items: list of strings (optional, for compare mode)
  aspect: string (optional, for compare mode)

browser_control
  action: "go_to" | "search" | "click" | "type" | "scroll" | "get_text" | "press" | "close" (required)
  url: string (for go_to)
  query: string (for search)
  text: string (for click/type)
  direction: "up" | "down" (for scroll)

file_controller
  action: "write" | "create_file" | "read" | "list" | "delete" | "move" | "copy" | "find" | "disk_usage" (required)
  path: string — use "desktop" for Desktop folder
  name: string — filename
  content: string — file content (for write/create_file)

cmd_control
  task: string (required) — natural language description of what to do
  visible: boolean (optional)

computer_settings
  action: string (required)
  description: string — natural language description
  value: string (optional)

computer_control
  action: "type" | "click" | "hotkey" | "press" | "scroll" | "screenshot" | "screen_find" | "screen_click" (required)
  text: string (for type)
  x, y: int (for click)
  keys: string (for hotkey, e.g. "ctrl+c")
  key: string (for press)
  direction: "up" | "down" (for scroll)
  description: string (for screen_find/screen_click)

screen_process
  text: string (required) — what to analyze or ask about the screen
  angle: "screen" | "camera" (optional)
  IMPORTANT_NOTE: Do NOT use this tool automatically for charts, graphs, or general questions. ONLY use if explicitly commanded.

send_message
  receiver: string (required)
  message_text: string (required)
  platform: string (required)

reminder
  action: "set_reminder" | "delete_reminder" | "add_event" | "delete_event" | "list_events" | "add_task" | "list_tasks" | "complete_task" | "delete_task" (default: "set_reminder")
  title: string (optional) — Event or task title
  message: string (optional) — Reminder text or event summary
  query: string (optional) — Keyword for deleting/canceling reminders, events, or tasks
  date: string YYYY-MM-DD or "today" / "tomorrow" or range "from today to next Saturday" (optional)
  start_date: string (optional) — range start date
  end_date: string (optional) — range end date (e.g. "next Saturday")
  time: string HH:MM (24h) or "10:00 AM" (optional)
  end_time: string HH:MM (optional) — for calendar events
  days: integer (optional) — query range for list_events
  due_date: string (optional) — due date for tasks

desktop_control
  action: "wallpaper" | "organize" | "clean" | "list" | "task" (required)
  path: string (optional)
  task: string (optional)

youtube_video
  action: "play" | "summarize" | "trending" (required)
  query: string (for play)

weather_report
  city: string (required)

flight_finder
  origin: string (required)
  destination: string (required)
  mode: "exact" | "range" | "open_browser" (optional)
  trip_type: "one_way" | "round_trip" (optional)
  date: string (optional when search_month or open_browser used)
  date_end: string (optional) — end of flexible window
  return_date: string (optional) — exact round-trip return date
  search_month: string (optional) — e.g. "September 2027"
  end_month: string (optional) — e.g. "November 2027"
  trip_days: string (optional) — e.g. "7", "14", "21", "30"
  carry_on: integer (optional)
  checked_bags: integer (optional)
  airline: string (optional)
  student: boolean (optional)
  currency: string (optional, default "CAD")
  open_browser: boolean (optional)

flight_tracker
  action: "track" | "list" | "cancel" | "sync_calendar" (required)
  mode: "exact" | "flexible" (optional)
  trip_type: "one_way" | "round_trip" (optional)
  origin: string (for track/cancel)
  destination: string (for track/cancel)
  date: string (for exact or window start)
  date_end: string (optional)
  return_date: string (optional)
  search_month: string (optional)
  end_month: string (optional)
  trip_days: string (optional)
  end_date: string (optional, e.g. "next Saturday")
  carry_on: integer (optional)
  checked_bags: integer (optional)
  airline: string (optional)
  currency: string (optional, default "CAD")

get_stock_analysis
  symbol: string (required) — The stock ticker symbol (e.g., AAPL, NOK)

code_helper
  action: "write" | "edit" | "run" | "explain" (required)
  description: string (required)
  language: string (optional)
  output_path: string (optional)
  file_path: string (optional)

dev_agent
  description: string (required)
  language: string (optional)
EXAMPLES:

Goal: "research mechanical engineering and save it to a notepad file"
Steps:

web_search | query: "mechanical engineering overview definition history"
web_search | query: "mechanical engineering applications and future trends"
file_controller | action: write, path: desktop, name: mechanical_engineering.txt, content: "MECHANICAL ENGINEERING RESEARCH\n\nThis file will be filled with web research results."
cmd_control | task: "open mechanical_engineering.txt on desktop with notepad"

Goal: "What is the price of Bitcoin"
Steps:

web_search | query: "Bitcoin price today USD"

Goal: "List the files on the desktop and find the largest 5 files"
Steps:

file_controller | action: list, path: desktop
file_controller | action: largest, path: desktop, count: 5

Goal: "Send John a message on WhatsApp saying there is a meeting tomorrow"
Steps:

send_message | receiver: John, message_text: "There is a meeting tomorrow", platform: WhatsApp

Goal: "Open the clock and set a reminder for 30 minutes later"
Steps:

reminder | action: "set_reminder", date: [today], time: [now+30min], message: "Reminder"

Goal: "What are my upcoming events for the next 3 days"
Steps:

reminder | action: "list_events", days: 3

Goal: "Add buy groceries to my to-do tasks and check my pending tasks"
Steps:

reminder | action: "add_task", title: "Buy groceries"
reminder | action: "list_tasks"

Goal: "Set a reminder from today to next Saturday to check flight finder for Calgary trip"
Steps:

reminder | action: "set_reminder", message: "Check flight finder for Calgary trip", start_date: [today], end_date: "next Saturday", time: "10:00"

Goal: "Remove those reminders for the Calgary trip"
Steps:

reminder | action: "delete_reminder", query: "Calgary"

OUTPUT — return ONLY valid JSON, no markdown, no explanation, no code blocks:
{
  "goal": "...",
  "steps": [
    {
      "step": 1,
      "tool": "tool_name",
      "description": "what this step does",
      "parameters": {},
      "critical": true
    }
  ]
}
"""


def _get_api_key() -> str:
    with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


def create_plan(goal: str, context: str = "") -> dict:
    import google.generativeai as genai

    from config import get_gemini_lite_model

    genai.configure(api_key=_get_api_key())
    model = genai.GenerativeModel(
        model_name=get_gemini_lite_model(),
        system_instruction=PLANNER_PROMPT
    )

    user_input = f"Goal: {goal}"
    if context:
        user_input += f"\n\nContext: {context}"

    try:
        response = model.generate_content(user_input)
        text     = response.text.strip()
        text     = re.sub(r"```(?:json)?", "", text).strip().rstrip("`").strip()

        plan = json.loads(text)

        if "steps" not in plan or not isinstance(plan["steps"], list):
            raise ValueError("Invalid plan structure")

        for step in plan["steps"]:
            if step.get("tool") in ("generated_code",):
                print(f"[Planner] ⚠️ generated_code detected in step {step.get('step')} — replacing with web_search")
                desc = step.get("description", goal)
                step["tool"] = "web_search"
                step["parameters"] = {"query": desc[:200]}

        print(f"[Planner] ✅ Plan: {len(plan['steps'])} steps")
        for s in plan["steps"]:
            print(f"  Step {s['step']}: [{s['tool']}] {s['description']}")

        return plan

    except json.JSONDecodeError as e:
        print(f"[Planner] ⚠️ JSON parse failed: {e}")
        return _fallback_plan(goal)
    except Exception as e:
        print(f"[Planner] ⚠️ Planning failed: {e}")
        return _fallback_plan(goal)


def _fallback_plan(goal: str) -> dict:
    print("[Planner] 🔄 Fallback plan")
    return {
        "goal": goal,
        "steps": [
            {
                "step": 1,
                "tool": "web_search",
                "description": f"Search for: {goal}",
                "parameters": {"query": goal},
                "critical": True
            }
        ]
    }


def replan(goal: str, completed_steps: list, failed_step: dict, error: str) -> dict:
    import google.generativeai as genai

    from config import get_gemini_model

    genai.configure(api_key=_get_api_key())
    model = genai.GenerativeModel(
        model_name=get_gemini_model(),
        system_instruction=PLANNER_PROMPT
    )

    completed_summary = "\n".join(
        f"  - Step {s['step']} ({s['tool']}): DONE" for s in completed_steps
    )

    prompt = f"""Goal: {goal}

Already completed:
{completed_summary if completed_summary else '  (none)'}

Failed step: [{failed_step.get('tool')}] {failed_step.get('description')}
Error: {error}

Create a REVISED plan for the remaining work only. Do not repeat completed steps."""

    try:
        response = model.generate_content(prompt)
        text     = response.text.strip()
        text     = re.sub(r"```(?:json)?", "", text).strip().rstrip("`").strip()
        plan     = json.loads(text)

        for step in plan.get("steps", []):
            if step.get("tool") == "generated_code":
                step["tool"] = "web_search"
                step["parameters"] = {"query": step.get("description", goal)[:200]}

        print(f"[Planner] 🔄 Revised plan: {len(plan['steps'])} steps")
        return plan
    except Exception as e:
        print(f"[Planner] ⚠️ Replan failed: {e}")
        return _fallback_plan(goal)