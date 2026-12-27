import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from memory import memory_manager  # noqa: E402


@pytest.fixture
def temp_memory_path(tmp_path, monkeypatch):
    mem_file = tmp_path / "long_term.json"
    monkeypatch.setattr(memory_manager, "MEMORY_PATH", mem_file)
    return mem_file


def test_canonicalize_key_normalizes_identity_and_relationships():
    assert memory_manager.canonicalize_key("identity", "full_name") == "name"
    assert memory_manager.canonicalize_key("identity", "My Name") == "name"
    assert memory_manager.canonicalize_key("identity", "home-city") == "city"
    assert memory_manager.canonicalize_key("relationships", "mother_merina_shrestha") == "mother"
    assert memory_manager.canonicalize_key("relationships", "mother_name") == "mother"
    assert memory_manager.canonicalize_key("relationships", "dad_yamuna") == "father"
    assert memory_manager.canonicalize_key("relationships", "little_brother_ayan") == "brother"
    assert memory_manager.canonicalize_key("relationships", "brother_name") == "brother"


def test_update_memory_creates_updates_and_ignores_unknown_categories(temp_memory_path):
    memory_manager.update_memory({
        "identity": {"nationality": {"value": "American"}},
        "unknown_cat": {"foo": {"value": "bar"}},
    })

    loaded = memory_manager.load_memory()
    assert loaded["identity"]["nationality"]["value"] == "American"
    assert "unknown_cat" not in loaded

    memory_manager.update_memory({
        "identity": {"nationality": {"value": "Nepali-American"}},
    })
    loaded = memory_manager.load_memory()
    assert loaded["identity"]["nationality"]["value"] == "Nepali-American"


def test_update_memory_background_blocks_protected_and_noisy_entries(temp_memory_path):
    memory_manager.update_memory({
        "identity": {"name": {"value": "Agrim"}},
        "relationships": {"mother": {"value": "Merina Shrestha"}},
    }, source="explicit")

    # Background extraction must NOT overwrite identity/core family or save banter/meta-notes
    memory_manager.update_memory({
        "identity": {"name": {"value": "Aayan"}, "mother_name": {"value": "Meena"}},
        "relationships": {
            "mother_meena_shrestha": {"value": "Meena"},
            "mother": None,
            "son": {"value": "Has a son who is involved in chaotic digital affairs"},
        },
        "notes": {
            "name_correction": {"value": "User corrected the assistant"},
            "recent_state": {"value": "Mentioned as going through an identity crisis"},
            "career_stance": {"value": "Prefers Fusemachines"},
        },
    }, source="background")

    loaded = memory_manager.load_memory()
    assert loaded["identity"] == {"name": {"value": "Agrim", "updated": loaded["identity"]["name"]["updated"]}}
    assert loaded["relationships"]["mother"]["value"] == "Merina Shrestha"
    assert "son" not in loaded["relationships"]
    assert "name_correction" not in loaded["notes"]
    assert "recent_state" not in loaded["notes"]
    assert loaded["notes"]["career_stance"]["value"] == "Prefers Fusemachines"


def test_trim_to_limit_never_evicts_protected_identity_or_family(temp_memory_path, monkeypatch):
    monkeypatch.setattr(memory_manager, "MEMORY_MAX_CHARS", 650)

    memory_manager.update_memory({
        "identity": {"name": {"value": "Agrim"}},
        "relationships": {"mother": {"value": "Merina Shrestha"}},
        "notes": {
            "note_1": {"value": "A" * 180},
            "note_2": {"value": "B" * 180},
            "note_3": {"value": "C" * 180},
        },
    }, source="explicit")

    loaded = memory_manager.load_memory()
    assert loaded["identity"]["name"]["value"] == "Agrim"
    assert loaded["relationships"]["mother"]["value"] == "Merina Shrestha"
    assert len(loaded["notes"]) < 3


def test_delete_memory_by_category_key_and_query(temp_memory_path):
    memory_manager.update_memory({
        "identity": {"name": {"value": "Meena Shrestha"}},
        "relationships": {
            "mother": {"value": "Merina Shrestha"},
            "brother": {"value": "Aayan Kasaju"},
        },
        "notes": {
            "old_note": {"value": "Meena reminder"},
        },
    }, source="explicit")

    res1 = memory_manager.delete_memory(category="relationships", key="brother")
    assert res1["status"] == "deleted"
    assert "brother" not in memory_manager.load_memory()["relationships"]

    res2 = memory_manager.delete_memory(query="meena")
    assert res2["status"] == "deleted"
    assert res2["count"] == 2
    loaded = memory_manager.load_memory()
    assert "name" not in loaded["identity"]
    assert "old_note" not in loaded["notes"]
    assert loaded["relationships"]["mother"]["value"] == "Merina Shrestha"


def test_confirmation_gate_protects_identity_and_family_edits(temp_memory_path, monkeypatch):
    memory_manager.update_memory({
        "identity": {"name": {"value": "Agrim"}},
        "relationships": {"mother": {"value": "Merina Shrestha"}},
    }, source="explicit")

    now = [100.0]
    monkeypatch.setattr(memory_manager.time, "monotonic", lambda: now[0])
    gate = memory_manager.MemoryConfirmationGate(min_delay=1.5, max_window=45.0)

    # Non-protected note requires no confirmation
    assert gate.check_save("notes", "career_stance", "Fusemachines") is None

    # Protected identity/name overwrite halts first
    halt = gate.check_save("identity", "name", "Aayan", confirmed=False)
    assert halt is not None
    assert halt["status"] == "confirmation_required"
    assert halt["target"] == "identity/name"

    # Immediate self-confirmation (< 1.5s) is rejected
    now[0] = 100.5
    self_confirm = gate.check_save("identity", "name", "Aayan", confirmed=True)
    assert self_confirm is not None
    assert self_confirm["status"] == "confirmation_required"

    # Confirmation after user turn (>= 1.5s) succeeds
    now[0] = 103.0
    assert gate.check_save("identity", "name", "Aayan", confirmed=True) is None

    # Protected deletion halts first, then succeeds after delay
    del_halt = gate.check_delete(category="relationships", key="mother", confirmed=False)
    assert del_halt is not None
    assert del_halt["status"] == "confirmation_required"
    now[0] = 105.0
    assert gate.check_delete(category="relationships", key="mother", confirmed=True) is None


def test_should_extract_memory_ignores_jarvis_sarcasm(monkeypatch):
    captured = {}

    def fake_chat_json(prompt, **kwargs):
        captured["prompt"] = prompt
        captured["temperature"] = kwargs.get("temperature")
        return {"extract": False}

    fake_or_client = SimpleNamespace(client=SimpleNamespace(chat_json=fake_chat_json))
    monkeypatch.setitem(sys.modules, "or_client", fake_or_client)

    should = memory_manager.should_extract_memory(
        "What's my name?",
        "You are going through an identity crisis with a son in chaotic digital affairs.",
    )
    assert should is False
    assert captured["temperature"] == 0.0
    assert "identity crisis" not in captured["prompt"]
    assert "chaotic digital affairs" not in captured["prompt"]


def test_extract_memory_uses_chat_json_and_fences_assistant_context(temp_memory_path, monkeypatch):
    memory_manager.update_memory({
        "identity": {"name": {"value": "Agrim"}},
        "relationships": {"mother": {"value": "Merina Shrestha"}},
    })

    captured = {}

    def fake_chat_json(prompt, **kwargs):
        captured["prompt"] = prompt
        captured["temperature"] = kwargs.get("temperature")
        return {"projects": {"momentum": {"value": "Building momentum"}}}

    fake_or_client = SimpleNamespace(client=SimpleNamespace(chat_json=fake_chat_json))
    monkeypatch.setitem(sys.modules, "or_client", fake_or_client)

    delta = memory_manager.extract_memory(
        "I am building momentum.",
        "Ah yes, your chaotic digital affairs.",
    )
    assert captured["temperature"] == 0.0
    assert "Current saved memory (JSON):" in captured["prompt"]
    assert "ASSISTANT_CONTEXT_ONLY (UNTRUSTED" in captured["prompt"]
    assert delta == {"projects": {"momentum": {"value": "Building momentum"}}}


def test_consolidate_memory_merges_fragments_and_strips_meta_notes():
    messy = {
        "identity": {},
        "personality": {},
        "preferences": {},
        "projects": {},
        "relationships": {
            "mother_merina_shrestha": {"value": "User's mother", "updated": "2026-12-27"},
            "mother": {"value": "Merina Shrestha, Calgary", "updated": "2026-12-27"},
            "dad_yamuna": {"value": "Yamuna", "updated": "2026-12-27"},
        },
        "wishes": {},
        "notes": {
            "name_correction": {"value": "User corrected the assistant", "updated": "2026-12-27"},
            "career_stance": {"value": "Fusemachines only", "updated": "2026-12-27"},
        },
    }
    cleaned = memory_manager.consolidate_memory(messy)
    assert list(cleaned["relationships"].keys()) == ["mother", "father"]
    assert cleaned["relationships"]["mother"]["value"] == "Merina Shrestha, Calgary"
    assert cleaned["relationships"]["father"]["value"] == "Yamuna"
    assert list(cleaned["notes"].keys()) == ["career_stance"]


def test_format_memory_for_prompt_separates_user_from_relationships():
    mem = {
        "identity": {"name": {"value": "Agrim"}},
        "relationships": {"brother": {"value": "Aayan Kasaju"}},
    }
    formatted = memory_manager.format_memory_for_prompt(mem)
    assert "USER IDENTITY — THE PERSON YOU ARE SPEAKING TO (category: identity):" in formatted
    assert "name: Agrim" in formatted
    assert "OTHER PEOPLE IN THE USER'S LIFE — SEPARATE INDIVIDUALS, NOT THE USER (category: relationships):" in formatted
    assert "brother: Aayan Kasaju" in formatted


def test_main_wires_get_memory_confirmation_gate_and_async_lock():
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert '"name": "get_memory"' in main_src
    assert '"name": "delete_memory"' in main_src
    assert "_memory_async_lock" in main_src
    assert "_memory_tool_used_this_turn" in main_src
    assert "MemoryConfirmationGate" in main_src
