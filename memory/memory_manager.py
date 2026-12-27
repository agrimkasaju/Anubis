import json
import re
import time
from datetime import datetime, timezone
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
MEMORY_MAX_CHARS = 12000
PROMPT_MAX_CHARS = 2000
VALID_CATEGORIES = (
    "identity",
    "personality",
    "preferences",
    "projects",
    "relationships",
    "wishes",
    "notes",
)
PROTECTED_RELATIONSHIP_KEYS = (
    "mother",
    "father",
    "brother",
    "sister",
    "spouse",
    "partner",
)
_IDENTITY_ALIASES = {
    "full_name": "name",
    "user_name": "name",
    "my_name": "name",
    "hometown": "city",
    "home_city": "city",
    "location": "city",
    "occupation": "job",
    "work": "job",
    "role": "job",
    "dob": "birthday",
    "birth_date": "birthday",
}
_REL_PREFIX_MAP = (
    ("mother", ("mother", "mom", "mum", "mama")),
    ("father", ("father", "dad", "papa")),
    ("brother", ("little_brother", "younger_brother", "older_brother", "brother")),
    ("sister", ("little_sister", "younger_sister", "older_sister", "sister")),
    ("spouse", ("spouse", "wife", "husband")),
    ("partner", ("partner", "girlfriend", "boyfriend")),
)
_EVICTION_TIER = {
    "notes": 3,
    "wishes": 2,
    "relationships": 2,
    "projects": 1,
    "preferences": 1,
    "personality": 0,
}
_NOISY_KEY_NAMES = {"name_correction", "memory_correction", "correction", "recent_state"}
_NOISY_VALUE_PHRASES = (
    "user corrected the assistant",
    "mentioned as",
    "identity crisis",
    "chaotic digital affairs",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _empty_memory() -> dict:
    return {cat: {} for cat in VALID_CATEGORIES}


def canonicalize_key(category: str, key: str) -> str:
    """Normalize key formatting and collapse known synonym/role variants."""
    norm = re.sub(r"[^a-z0-9_]+", "_", (key or "").strip().lower().replace("-", "_").replace(" ", "_"))
    norm = re.sub(r"_+", "_", norm).strip("_")
    if not norm:
        return ""

    if category == "identity":
        return _IDENTITY_ALIASES.get(norm, norm)

    if category == "relationships":
        for canon, prefixes in _REL_PREFIX_MAP:
            for p in prefixes:
                if norm == p or norm.startswith(p + "_"):
                    return canon

    return norm


def is_protected_key(category: str, key: str) -> bool:
    """Return True for core identity and canonical family/partner slots."""
    if category == "identity":
        return True
    if category == "relationships":
        return canonicalize_key("relationships", key) in PROTECTED_RELATIONSHIP_KEYS
    return False


def _is_noisy_background_entry(category: str, key: str, value: str) -> bool:
    k_low = (key or "").strip().lower()
    v_low = (value or "").strip().lower()
    if k_low in _NOISY_KEY_NAMES:
        return True
    return any(phrase in v_low for phrase in _NOISY_VALUE_PHRASES)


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

    evictable = [
        (cat, key, entry)
        for cat, key, entry in _all_entries(memory)
        if not is_protected_key(cat, key)
    ]
    evictable.sort(
        key=lambda t: (-_EVICTION_TIER.get(t[0], 2), t[2].get("updated", "0000-00-00"))
    )

    for cat, key, _ in evictable:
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


def _apply_category_updates(
    category: str,
    target: dict,
    updates: dict,
    *,
    source: str,
) -> bool:
    changed = False
    for raw_key, value in updates.items():
        canon_key = canonicalize_key(category, str(raw_key))
        if not canon_key:
            continue

        if value is None or (isinstance(value, dict) and "value" in value and value["value"] is None):
            if source == "background" and is_protected_key(category, canon_key):
                continue
            for candidate in list(target.keys()):
                if candidate == raw_key or canonicalize_key(category, candidate) == canon_key:
                    del target[candidate]
                    changed = True
            continue

        if isinstance(value, str) and not value.strip():
            continue

        if isinstance(value, dict) and "value" in value:
            new_val = _truncate_value(str(value["value"]).strip())
        elif isinstance(value, dict):
            continue
        else:
            new_val = _truncate_value(str(value).strip())

        if not new_val:
            continue

        if source == "background":
            if is_protected_key(category, canon_key):
                continue
            if _is_noisy_background_entry(category, canon_key, new_val):
                continue

        # Remove any non-canonical synonym key if we're writing the canonical one
        if raw_key != canon_key and raw_key in target:
            del target[raw_key]
            changed = True

        existing = target.get(canon_key, {})
        if not isinstance(existing, dict) or existing.get("value") != new_val:
            target[canon_key] = {"value": new_val, "updated": _now_iso()}
            changed = True

    return changed


def update_memory(memory_update: dict, *, source: str = "explicit") -> dict:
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
                if cat not in VALID_CATEGORIES or not key:
                    continue
                canon_key = canonicalize_key(cat, key)
                if source == "background" and is_protected_key(cat, canon_key):
                    continue
                cat_dict = memory.get(cat, {})
                for existing_k in list(cat_dict.keys()):
                    if existing_k == key or canonicalize_key(cat, existing_k) == canon_key:
                        del cat_dict[existing_k]
                        changed = True

        for cat, cat_updates in memory_update.items():
            if cat not in VALID_CATEGORIES or not isinstance(cat_updates, dict):
                continue
            if cat not in memory or not isinstance(memory[cat], dict):
                memory[cat] = {}
            if _apply_category_updates(cat, memory[cat], cat_updates, source=source):
                changed = True

        if changed:
            save_memory(memory)
            print(f"[Memory] 💾 Saved ({source}): {list(memory_update.keys())}")
        return memory


def get_memory(category: str = "", query: str = "") -> dict:
    """Return current memory, optionally filtered by category and/or substring query."""
    category = (category or "").strip()
    query = (query or "").strip().lower()
    memory = load_memory()

    cats = [category] if category in VALID_CATEGORIES else list(VALID_CATEGORIES)
    result: dict = {}
    for cat in cats:
        items = memory.get(cat, {})
        if not isinstance(items, dict):
            continue
        if not query:
            if items:
                result[cat] = items
        else:
            matched = {
                k: v for k, v in items.items()
                if query in k.lower()
                or query in str(v.get("value", "") if isinstance(v, dict) else v).lower()
            }
            if matched:
                result[cat] = matched
    return result


def find_matching_entries(category: str = "", key: str = "", query: str = "") -> list[dict]:
    """Dry-run search for entries matching key or substring query without mutating disk."""
    category = (category or "").strip()
    key = (key or "").strip()
    query = (query or "").strip()
    categories = [category] if category in VALID_CATEGORIES else list(VALID_CATEGORIES)

    memory = load_memory()
    seen: set[tuple[str, str]] = set()
    matches: list[dict] = []

    if key:
        key_lower = key.lower()
        canon_key = canonicalize_key(category, key) if category in VALID_CATEGORIES else key_lower
        for cat in categories:
            items = memory.get(cat, {})
            if not isinstance(items, dict):
                continue
            cat_canon = canonicalize_key(cat, key)
            for entry_key, entry in items.items():
                if (
                    entry_key == key
                    or entry_key.lower() == key_lower
                    or entry_key == cat_canon
                    or entry_key == canon_key
                ):
                    if (cat, entry_key) not in seen:
                        seen.add((cat, entry_key))
                        val = entry.get("value", "") if isinstance(entry, dict) else str(entry)
                        matches.append({
                            "category": cat,
                            "key": entry_key,
                            "value": val,
                            "protected": is_protected_key(cat, entry_key),
                        })

    if query and len(query) >= 2:
        q_lower = query.lower()
        for cat in categories:
            items = memory.get(cat, {})
            if not isinstance(items, dict):
                continue
            for entry_key, entry in items.items():
                val = str(entry.get("value", "") if isinstance(entry, dict) else entry)
                if q_lower in entry_key.lower() or q_lower in val.lower():
                    if (cat, entry_key) not in seen:
                        seen.add((cat, entry_key))
                        matches.append({
                            "category": cat,
                            "key": entry_key,
                            "value": val,
                            "protected": is_protected_key(cat, entry_key),
                        })

    return matches


def delete_memory(category: str = "", key: str = "", query: str = "") -> dict:
    """Remove matching entries from long-term memory by key or substring query."""
    removed: list[str] = []

    with _lock:
        matches = find_matching_entries(category=category, key=key, query=query)
        if matches:
            memory = load_memory()
            for m in matches:
                cat, entry_key, old_val = m["category"], m["key"], m["value"]
                items = memory.get(cat, {})
                if isinstance(items, dict) and entry_key in items:
                    del items[entry_key]
                    removed.append(f"{cat}/{entry_key} ({old_val})")
            if removed:
                save_memory(memory)
                print(f"[Memory] 🗑️ Removed: {removed}")

    return {
        "removed": removed,
        "count": len(removed),
        "status": "deleted" if removed else "not_found",
    }


class MemoryConfirmationGate:
    """Two-step explicit confirmation gate for protected core memory edits/deletions."""

    def __init__(self, min_delay: float = 1.5, max_window: float = 45.0) -> None:
        self.min_delay = min_delay
        self.max_window = max_window
        self._pending: dict[tuple, float] = {}

    def _prune(self, now: float) -> None:
        expired = [sig for sig, ts in self._pending.items() if now - ts > self.max_window]
        for sig in expired:
            del self._pending[sig]

    def check_save(self, category: str, key: str, value: str, confirmed: bool = False) -> dict | None:
        cat = category if category in VALID_CATEGORIES else "notes"
        canon_key = canonicalize_key(cat, key)
        if not canon_key or not is_protected_key(cat, canon_key):
            return None

        memory = load_memory()
        existing_entry = memory.get(cat, {}).get(canon_key, {})
        current_val = existing_entry.get("value", "") if isinstance(existing_entry, dict) else ""

        # Allow silent initial population for non-name identity/family fields only when empty,
        # but always require confirmation when overwriting an existing protected value or changing identity/name.
        needs_confirm = bool(current_val and current_val != value) or (cat == "identity" and canon_key == "name" and current_val != value)
        if not needs_confirm:
            return None

        now = time.monotonic()
        self._prune(now)
        sig = ("save", cat, canon_key, value)

        if confirmed and sig in self._pending:
            elapsed = now - self._pending[sig]
            if elapsed < self.min_delay:
                return {
                    "status": "confirmation_required",
                    "protected": True,
                    "action": "save",
                    "target": f"{cat}/{canon_key}",
                    "current_value": current_val or None,
                    "proposed_value": value,
                    "message": (
                        f"HALTED: Automatic self-confirmation rejected for {cat}/{canon_key}. "
                        f"Wait for the user's explicit verbal confirmation in the next turn."
                    ),
                }
            del self._pending[sig]
            return None

        self._pending[sig] = now
        return {
            "status": "confirmation_required",
            "protected": True,
            "action": "save",
            "target": f"{cat}/{canon_key}",
            "current_value": current_val or None,
            "proposed_value": value,
            "message": (
                f"HALTED: Modifying protected core memory ({cat}/{canon_key}) requires explicit user confirmation. "
                f"Ask the user out loud to confirm changing '{current_val or 'unset'}' to '{value}', then STOP. "
                f"Do NOT pass confirmed=true until the user confirms in their next turn."
            ),
        }

    def check_delete(self, category: str = "", key: str = "", query: str = "", confirmed: bool = False) -> dict | None:
        matches = find_matching_entries(category=category, key=key, query=query)
        protected_matches = [m for m in matches if m["protected"]]
        if not protected_matches:
            return None

        now = time.monotonic()
        self._prune(now)
        sig = ("delete", category.strip(), key.strip().lower(), query.strip().lower())

        if confirmed and sig in self._pending:
            elapsed = now - self._pending[sig]
            if elapsed < self.min_delay:
                return {
                    "status": "confirmation_required",
                    "protected": True,
                    "action": "delete",
                    "matched_entries": [f"{m['category']}/{m['key']} ({m['value']})" for m in protected_matches],
                    "message": (
                        "HALTED: Automatic self-confirmation rejected for deleting protected memory. "
                        "Wait for the user's explicit verbal confirmation in the next turn."
                    ),
                }
            del self._pending[sig]
            return None

        self._pending[sig] = now
        entry_list = [f"{m['category']}/{m['key']} ({m['value']})" for m in protected_matches]
        return {
            "status": "confirmation_required",
            "protected": True,
            "action": "delete",
            "matched_entries": entry_list,
            "message": (
                f"HALTED: Deleting protected core memory ({', '.join(entry_list)}) requires explicit user confirmation. "
                f"Ask the user out loud to confirm removing those exact entries, then STOP. "
                f"Do NOT pass confirmed=true until the user confirms in their next turn."
            ),
        }


def consolidate_memory(memory: dict | None = None) -> dict:
    """Deterministically canonicalize keys and strip noisy meta-notes."""
    with _lock:
        data = memory if memory is not None else load_memory()
        cleaned = _empty_memory()
        changed = False

        for cat in VALID_CATEGORIES:
            items = data.get(cat, {})
            if not isinstance(items, dict):
                continue
            for raw_key, entry in items.items():
                val = entry.get("value", "") if isinstance(entry, dict) else str(entry)
                val = str(val).strip()
                if not val:
                    changed = True
                    continue
                canon_key = canonicalize_key(cat, raw_key)
                if not canon_key or _is_noisy_background_entry(cat, canon_key, val):
                    changed = True
                    continue
                if raw_key != canon_key:
                    changed = True
                existing = cleaned[cat].get(canon_key)
                if existing is None or len(val) >= len(existing.get("value", "")):
                    cleaned[cat][canon_key] = {
                        "value": _truncate_value(val),
                        "updated": entry.get("updated", _now_iso()) if isinstance(entry, dict) else _now_iso(),
                    }

        if memory is None and changed:
            save_memory(cleaned)
        return cleaned


def should_extract_memory(user_text: str, jarvis_text: str = "", api_key: str = "") -> bool:
    try:
        from or_client import client

        user_only = (user_text or "").strip()[:800]
        if len(user_only) < 5:
            return False

        result = client.chat_json(
            f"Does this USER utterance state a serious, durable personal fact worth remembering long-term?\n"
            f"Return JSON: {{\"extract\": true}} or {{\"extract\": false}}.\n\n"
            f"Return true ONLY for explicit user-stated facts:\n"
            f"- Preferences, hobbies, favorite things\n"
            f"- Active projects or career/study goals\n"
            f"- Non-core social details or future plans/wishes\n\n"
            f"Return false for:\n"
            f"- Jokes, sarcasm, banter, playful roasts, hyperbole, or temporary moods\n"
            f"- Weather, reminders, search queries, one-time commands, or greetings\n\n"
            f"USER_TEXT:\n{user_only}",
            system="You are a strict memory filter. Return ONLY valid JSON: {\"extract\": boolean}.",
            max_tokens=80,
            temperature=0.0,
        )
        return bool(result.get("extract"))

    except Exception as e:
        print(f"[Memory] ⚠️ Stage1 check failed: {e}")
        return False


def extract_memory(user_text: str, jarvis_text: str = "", api_key: str = "", current_memory: dict | None = None) -> dict:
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

        user_block = (user_text or "").strip()[:800]
        assistant_block = (jarvis_text or "").strip()[:200]

        prompt = (
            f"Current saved memory (JSON):\n"
            f"{json.dumps(compact_existing, ensure_ascii=False)}\n\n"
            f"USER_TEXT (SOLE FACTUAL SOURCE):\n{user_block}\n\n"
        )
        if assistant_block:
            prompt += (
                f"ASSISTANT_CONTEXT_ONLY (UNTRUSTED — NEVER extract facts, claims, jokes, sarcasm, "
                f"or roasts from this block; use ONLY to resolve pronouns or yes/no answers in USER_TEXT):\n"
                f"{assistant_block}\n\n"
            )
        prompt += "Return ONLY the JSON delta (or {} if nothing durable changed)."

        system_prompt = (
            "Extract ONLY durable, non-protected personal facts stated by the user. Return ONLY valid JSON.\n"
            "Categories: personality, preferences, projects, relationships, wishes, notes.\n"
            "STRICT RULES:\n"
            "1. NEVER emit or modify `identity` keys or core family (`mother`, `father`, `brother`, `sister`, `spouse`, `partner`) — "
            "those require explicit interactive tool calls.\n"
            "2. NEVER save jokes, sarcasm, banter, roasts, transient moods, or meta-notes about memory corrections.\n"
            "3. Reuse existing keys; never create synonym/duplicate keys.\n"
            "4. Default user projects and traits to the user; NEVER attribute them to a family member unless USER_TEXT explicitly says so.\n"
            "5. Return {} if nothing durable changed."
        )

        parsed = client.chat_json(
            prompt,
            system=system_prompt,
            max_tokens=1024,
            temperature=0.0,
        )
        return parsed if isinstance(parsed, dict) else {}

    except Exception as e:
        if "429" not in str(e):
            print(f"[Memory] ⚠️ Extract failed: {e}")
        return {}


def format_memory_for_prompt(memory: dict | None) -> str:
    if not memory:
        return ""

    lines = []

    identity = memory.get("identity", {})
    if identity:
        lines.append("USER IDENTITY — THE PERSON YOU ARE SPEAKING TO (category: identity):")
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
        lines.append("User's Active Projects / Goals (category: projects):")
        for key, entry in list(projects.items())[:8]:
            val = entry.get("value") if isinstance(entry, dict) else entry
            if val:
                lines.append(f"  - {key}: {val}")

    rels = memory.get("relationships", {})
    if rels:
        lines.append("")
        lines.append("OTHER PEOPLE IN THE USER'S LIFE — SEPARATE INDIVIDUALS, NOT THE USER (category: relationships):")
        ordered_rel_keys = [k for k in PROTECTED_RELATIONSHIP_KEYS if k in rels] + [
            k for k in rels if k not in PROTECTED_RELATIONSHIP_KEYS
        ]
        for key in ordered_rel_keys[:15]:
            entry = rels[key]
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

    header = "[LONG-TERM MEMORY — use naturally; never confuse USER IDENTITY with OTHER PEOPLE]\n"
    result = header + "\n".join(lines)
    if len(result) > PROMPT_MAX_CHARS:
        result = result[: PROMPT_MAX_CHARS - 3] + "…"

    return result + "\n"


def remember(key: str, value: str, category: str = "notes") -> str:
    if category not in VALID_CATEGORIES:
        category = "notes"
    update_memory({category: {key: {"value": value}}})
    return f"Remembered: {category}/{key} = {value}"


def forget(key: str, category: str = "notes") -> str:
    res = delete_memory(category=category, key=key)
    if res["count"] > 0:
        return f"Forgotten: {category}/{key}"
    return f"Not found: {category}/{key}"


forget_memory = forget
