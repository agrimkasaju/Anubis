import json
import re
from datetime import datetime
from threading import RLock
from pathlib import Path
import sys


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR         = get_base_dir()
MEMORY_PATH      = BASE_DIR / "memory" / "long_term.json"
_lock            = RLock()
MAX_VALUE_LENGTH = 380
MEMORY_MAX_CHARS = 2200
VALID_CATEGORIES = (
    "identity",
    "personality",
    "preferences",
    "projects",
    "relationships",
    "wishes",
    "notes",
)


def _empty_memory() -> dict:
    return {cat: {} for cat in VALID_CATEGORIES}


def load_memory() -> dict:
    if not MEMORY_PATH.exists():
        return _empty_memory()

    with _lock:
        try:
            data = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                base = _empty_memory()
                for key in base:
                    if key not in data:
                        data[key] = {}
                return data
            return _empty_memory()
        except Exception as e:
            print(f"[Memory] ⚠️ Load error: {e}")
            return _empty_memory()


def _all_entries(memory: dict) -> list[tuple]:
    entries = []
    for cat, items in memory.items():
        if not isinstance(items, dict):
            continue
        for key, entry in items.items():
            if isinstance(entry, dict) and "value" in entry:
                entries.append((cat, key, entry))
    return entries


def _trim_to_limit(memory: dict) -> dict:
    serialized = json.dumps(memory, ensure_ascii=False)
    if len(serialized) <= MEMORY_MAX_CHARS:
        return memory

    entries = _all_entries(memory)
    entries.sort(key=lambda t: t[2].get("updated", "0000-00-00"))

    for cat, key, _ in entries:
        if len(json.dumps(memory, ensure_ascii=False)) <= MEMORY_MAX_CHARS:
            break
        del memory[cat][key]
        print(f"[Memory] 🗑️  Trimmed {cat}/{key} (limit: {MEMORY_MAX_CHARS} chars)")

    return memory


def save_memory(memory: dict) -> None:
    if not isinstance(memory, dict):
        return

    memory = _trim_to_limit(memory)

    MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        MEMORY_PATH.write_text(
            json.dumps(memory, indent=2, ensure_ascii=False),
            encoding="utf-8"
        )


def _truncate_value(val: str) -> str:
    if isinstance(val, str) and len(val) > MAX_VALUE_LENGTH:
        return val[:MAX_VALUE_LENGTH].rstrip() + "…"
    return val


def _recursive_update(target: dict, updates: dict) -> bool:
    changed = False
    for key, value in updates.items():
        if value is None:
            if key in target:
                del target[key]
                changed = True
            continue
        if isinstance(value, str) and not value.strip():
            continue

        if isinstance(value, dict) and "value" not in value:
            if key not in target or not isinstance(target[key], dict):
                target[key] = {}
                changed = True
            if _recursive_update(target[key], value):
                changed = True
        else:
            if isinstance(value, dict) and "value" in value:
                if value["value"] is None:
                    if key in target:
                        del target[key]
                        changed = True
                    continue
                new_val = _truncate_value(str(value["value"]))
            else:
                new_val = _truncate_value(str(value))

            entry    = {"value": new_val, "updated": datetime.now().strftime("%Y-%m-%d")}
            existing = target.get(key, {})
            if not isinstance(existing, dict) or existing.get("value") != new_val:
                target[key] = entry
                changed = True

    return changed


def update_memory(memory_update: dict) -> dict:
    if not isinstance(memory_update, dict) or not memory_update:
        return load_memory()

    with _lock:
        memory = load_memory()
        changed = False

        deletes = memory_update.get("delete")
        if deletes is None:
            deletes = memory_update.get("_delete")
        if isinstance(deletes, list):
            for item in deletes:
                cat, key = "", ""
                if isinstance(item, str) and "/" in item:
                    cat, key = item.split("/", 1)
                elif isinstance(item, dict):
                    cat = str(item.get("category", ""))
                    key = str(item.get("key", ""))
                cat, key = cat.strip(), key.strip()
                if cat in VALID_CATEGORIES and key in memory.get(cat, {}):
                    del memory[cat][key]
                    changed = True

        filtered = {k: v for k, v in memory_update.items() if k in VALID_CATEGORIES}
        if filtered and _recursive_update(memory, filtered):
            changed = True

        if changed:
            save_memory(memory)
            print(f"[Memory] 💾 Saved: {list(memory_update.keys())}")
        return memory


def delete_memory(category: str = "", key: str = "", query: str = "") -> dict:
    """Remove matching entries from long-term memory by key or substring query."""
    category = (category or "").strip()
    key = (key or "").strip()
    query = (query or "").strip()

    categories = [category] if category in VALID_CATEGORIES else list(VALID_CATEGORIES)
    removed: list[str] = []

    with _lock:
        memory = load_memory()

        if key:
            key_lower = key.lower()
            for cat in categories:
                items = memory.get(cat, {})
                if not isinstance(items, dict):
                    continue
                for entry_key in list(items.keys()):
                    if entry_key == key or entry_key.lower() == key_lower:
                        entry = items.pop(entry_key)
                        old_val = entry.get("value", "") if isinstance(entry, dict) else entry
                        removed.append(f"{cat}/{entry_key} ({old_val})")

        if query and len(query) >= 2:
            q_lower = query.lower()
            for cat in categories:
                items = memory.get(cat, {})
                if not isinstance(items, dict):
                    continue
                for entry_key in list(items.keys()):
                    entry = items[entry_key]
                    val_str = str(entry.get("value", "") if isinstance(entry, dict) else entry)
                    if q_lower in entry_key.lower() or q_lower in val_str.lower():
                        del items[entry_key]
                        removed.append(f"{cat}/{entry_key} ({val_str})")

        if removed:
            save_memory(memory)
            print(f"[Memory] 🗑️ Removed: {removed}")

    return {
        "removed": removed,
        "count": len(removed),
        "status": "deleted" if removed else "not_found",
    }


def should_extract_memory(user_text: str, jarvis_text: str, api_key: str = "") -> bool:
    try:
        from or_client import client

        combined = f"User: {user_text[:300]}\nJarvis: {jarvis_text[:1000]}"

        result = client.chat(
            f"Does this conversation contain ANY of the following?\n"
            f"- Personal facts (name, age, city, job, birthday, nationality)\n"
            f"- Personality or speaking style preferences (slang, casual/formal vibes, humor, tone)\n"
            f"- Preferences or favorites (food, color, music, sport, game, film, book, etc.)\n"
            f"- Active projects or goals the user is working on\n"
            f"- People in the user's life (friends, family, partner, colleagues)\n"
            f"- Things the user wants to do or buy in the future\n"
            f"- Corrections, updates, or requests to forget/remove/delete previously stored personal facts or people\n"
            f"- Any other fact or personality trait worth remembering long-term\n\n"
            f"Reply only YES or NO.\n\nConversation:\n{combined}",
            system="You are a memory relevance checker. Reply only YES or NO.",
            max_tokens=5,
            temperature=0.0,
        )
        return "YES" in result.upper()

    except Exception as e:
        print(f"[Memory] ⚠️ Stage1 check failed: {e}")
        return False


def extract_memory(user_text: str, jarvis_text: str, api_key: str = "", current_memory: dict | None = None) -> dict:
    try:
        from or_client import client

        existing = current_memory if current_memory is not None else load_memory()
        compact_existing = {
            cat: {
                k: v["value"]
                for k, v in items.items()
                if isinstance(v, dict) and "value" in v
            }
            for cat, items in existing.items()
            if isinstance(items, dict) and items
        }
        compact_existing = {k: v for k, v in compact_existing.items() if v}

        combined = f"User: {user_text[:800]}\nJarvis: {jarvis_text[:500]}"

        raw = client.chat(
            f"Update long-term memory based on this conversation and the current saved memory. Any language.\n"
            f"Return ONLY valid JSON containing the delta (updates and deletions). Use {{}} if nothing changed.\n\n"
            f"Current saved memory (JSON):\n"
            f"{json.dumps(compact_existing, ensure_ascii=False)}\n\n"
            f"Category guide:\n"
            f"  identity      → the USER's own name, age, birthday, city, country, job, school, nationality, language\n"
            f"  personality   → tone of voice, slang usage, casual/formal preferences, speech mannerisms,\n"
            f"                  humor, nickname, how the user likes to talk or be spoken to\n"
            f"  preferences   → favorites or preferred things (favorite_food, favorite_color, etc.)\n"
            f"  projects      → projects being built, ongoing work, goals, ideas in progress\n"
            f"  relationships → people mentioned: friends, family, partner, colleagues\n"
            f"  wishes        → future plans, things to buy, travel plans, dreams\n"
            f"  notes         → anything else worth remembering (habits, schedule, etc.)\n\n"
            f"IMPORTANT:\n"
            f"- Reuse existing keys from current saved memory when updating a fact (do NOT create synonym or duplicate keys).\n"
            f"- If the user corrects a fact or asks to remove/forget an entry or person, set any obsolete/wrong/duplicate keys to null\n"
            f"  (e.g. {{\"relationships\": {{\"mother_meena_shrestha\": null, \"mother\": {{\"value\": \"Merina Shrestha\"}}}}}})\n"
            f"  and update the canonical key with the corrected value. NEVER save a correction request as a new note while leaving the wrong entry.\n"
            f"- NEVER store another person's name under identity.name (identity.name is strictly the user's own name).\n"
            f"- Be selective: only include facts that are new, updated, or deleted. Return {{}} if nothing changed.\n"
            f"- Skip: weather, reminders, search results, one-time commands.\n"
            f"- Use concise English values regardless of conversation language.\n\n"
            f"Format:\n"
            f'{{"identity":{{"name":{{"value":"Ali"}}}},\n'
            f' "relationships":{{"old_wrong_key":null,"mother":{{"value":"Merina Shrestha"}}}}}}\n\n'
            f"Conversation:\n{combined}\n\nJSON:",
            system="Return ONLY valid JSON. No markdown, no explanation, no extra text.",
            max_tokens=1024,
            temperature=0.2,
        )

        clean = raw.strip()
        clean = re.sub(r"```(?:json)?", "", clean).strip().rstrip("`").strip()

        if not clean or clean == "{}":
            return {}

        parsed = json.loads(clean)
        return parsed if isinstance(parsed, dict) else {}

    except json.JSONDecodeError:
        return {}
    except Exception as e:
        if "429" not in str(e):
            print(f"[Memory] ⚠️ Extract failed: {e}")
        return {}


def format_memory_for_prompt(memory: dict | None) -> str:
    if not memory:
        return ""

    lines = []

    identity  = memory.get("identity", {})
    if identity:
        lines.append("Identity (category: identity):")
        id_fields = ["name", "age", "birthday", "city", "job", "language", "school", "nationality"]
        for field in id_fields:
            entry = identity.get(field)
            if entry:
                val = entry.get("value") if isinstance(entry, dict) else entry
                if val:
                    lines.append(f"  - {field}: {val}")
        for key, entry in identity.items():
            if key in id_fields:
                continue
            val = entry.get("value") if isinstance(entry, dict) else entry
            if val:
                lines.append(f"  - {key}: {val}")

    personality = memory.get("personality", {})
    if personality:
        lines.append("")
        lines.append("Personality & Speaking Vibe (category: personality; adopt and mirror this tone):")
        for key, entry in list(personality.items())[:10]:
            val = entry.get("value") if isinstance(entry, dict) else entry
            if val:
                lines.append(f"  - {key}: {val}")

    prefs = memory.get("preferences", {})
    if prefs:
        lines.append("")
        lines.append("Preferences (category: preferences):")
        for key, entry in list(prefs.items())[:15]:
            val = entry.get("value") if isinstance(entry, dict) else entry
            if val:
                lines.append(f"  - {key}: {val}")

    projects = memory.get("projects", {})
    if projects:
        lines.append("")
        lines.append("Active Projects / Goals (category: projects):")
        for key, entry in list(projects.items())[:8]:
            val = entry.get("value") if isinstance(entry, dict) else entry
            if val:
                lines.append(f"  - {key}: {val}")

    rels = memory.get("relationships", {})
    if rels:
        lines.append("")
        lines.append("People in their life (category: relationships):")
        for key, entry in list(rels.items())[:10]:
            val = entry.get("value") if isinstance(entry, dict) else entry
            if val:
                lines.append(f"  - {key}: {val}")

    wishes = memory.get("wishes", {})
    if wishes:
        lines.append("")
        lines.append("Wishes / Plans / Wants (category: wishes):")
        for key, entry in list(wishes.items())[:8]:
            val = entry.get("value") if isinstance(entry, dict) else entry
            if val:
                lines.append(f"  - {key}: {val}")

    notes = memory.get("notes", {})
    if notes:
        lines.append("")
        lines.append("Other notes (category: notes):")
        for key, entry in list(notes.items())[:8]:
            val = entry.get("value") if isinstance(entry, dict) else entry
            if val:
                lines.append(f"  - {key}: {val}")

    if not lines:
        return ""

    header = "[WHAT YOU KNOW ABOUT THIS PERSON — use naturally, never recite like a list]\n"
    result = header + "\n".join(lines)
    if len(result) > 2000:
        result = result[:1997] + "…"

    return result + "\n"


def remember(key: str, value: str, category: str = "notes") -> str:
    if category not in VALID_CATEGORIES:
        category = "notes"
    update_memory({category: {key: {"value": value}}})
    return f"Remembered: {category}/{key} = {value}"


def forget(key: str, category: str = "notes") -> str:
    memory = load_memory()
    cat    = memory.get(category, {})
    if key in cat:
        del cat[key]
        memory[category] = cat
        save_memory(memory)
        return f"Forgotten: {category}/{key}"
    return f"Not found: {category}/{key}"

forget_memory = forget