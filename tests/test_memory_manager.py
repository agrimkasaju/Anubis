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


def test_update_memory_deletes_via_none_and_delete_list(temp_memory_path):
    memory_manager.update_memory({
        "identity": {"name": {"value": "Meena Shrestha"}, "mother_name": {"value": "Meena"}},
        "relationships": {
            "mother_meena_shrestha": {"value": "User's mother"},
            "mother": {"value": "Merina Shrestha"},
            "brother_ayan": {"value": "User's brother"},
        },
        "notes": {"name_correction": {"value": "old note"}},
    })

    memory_manager.update_memory({
        "identity": {"name": None, "mother_name": {"value": None}},
        "delete": [
            "relationships/mother_meena_shrestha",
            {"category": "notes", "key": "name_correction"},
        ],
    })

    loaded = memory_manager.load_memory()
    assert "name" not in loaded["identity"]
    assert "mother_name" not in loaded["identity"]
    assert "mother_meena_shrestha" not in loaded["relationships"]
    assert "name_correction" not in loaded["notes"]
    assert loaded["relationships"]["mother"]["value"] == "Merina Shrestha"
    assert loaded["relationships"]["brother_ayan"]["value"] == "User's brother"


def test_delete_memory_by_category_key_across_categories_and_query(temp_memory_path):
    memory_manager.update_memory({
        "identity": {"name": {"value": "Meena Shrestha"}, "mother_name": {"value": "Meena"}},
        "relationships": {
            "mother_meena_shrestha": {"value": "User's mother"},
            "mother": {"value": "Merina Shrestha"},
            "brother_ayan": {"value": "User's brother"},
        },
        "notes": {
            "name_correction": {"value": "Use Merina Shrestha instead of Meena Shrestha"},
        },
    })

    # Exact category + key
    res1 = memory_manager.delete_memory(category="relationships", key="brother_ayan")
    assert res1["status"] == "deleted"
    assert res1["count"] == 1
    assert "brother_ayan" not in memory_manager.load_memory()["relationships"]

    # Query-based purge (reproduces Meena -> Merina Shrestha scenario)
    res2 = memory_manager.delete_memory(query="meena")
    assert res2["status"] == "deleted"
    assert res2["count"] == 4
    loaded = memory_manager.load_memory()
    assert "name" not in loaded["identity"]
    assert "mother_name" not in loaded["identity"]
    assert "mother_meena_shrestha" not in loaded["relationships"]
    assert "name_correction" not in loaded["notes"]
    assert loaded["relationships"]["mother"]["value"] == "Merina Shrestha"

    # Key across categories (case-insensitive)
    res3 = memory_manager.delete_memory(key="MOTHER")
    assert res3["status"] == "deleted"
    assert res3["count"] == 1
    assert "mother" not in memory_manager.load_memory()["relationships"]


def test_delete_memory_safety_for_short_query_and_not_found(temp_memory_path):
    memory_manager.update_memory({"identity": {"nationality": {"value": "American"}}})

    short_res = memory_manager.delete_memory(query="a")
    assert short_res["status"] == "not_found"
    assert short_res["count"] == 0
    assert memory_manager.load_memory()["identity"]["nationality"]["value"] == "American"

    missing_res = memory_manager.delete_memory(category="identity", key="nonexistent")
    assert missing_res["status"] == "not_found"
    assert missing_res["count"] == 0


def test_extract_memory_includes_current_memory_and_applies_null_deletions(temp_memory_path, monkeypatch):
    memory_manager.update_memory({
        "identity": {"mother_name": {"value": "Meena"}},
        "relationships": {"mother_meena_shrestha": {"value": "User's mother"}},
    })

    captured = {}

    def fake_chat(prompt, **kwargs):
        captured["prompt"] = prompt
        return json.dumps({
            "identity": {"mother_name": None},
            "relationships": {
                "mother_meena_shrestha": None,
                "mother": {"value": "Merina Shrestha"},
            },
        })

    fake_or_client = SimpleNamespace(client=SimpleNamespace(chat=fake_chat))
    monkeypatch.setitem(sys.modules, "or_client", fake_or_client)

    delta = memory_manager.extract_memory(
        "No, my mother is Merina Shrestha, remove Meena.",
        "I will update that.",
    )
    assert "Current saved memory (JSON):" in captured["prompt"]
    assert "mother_meena_shrestha" in captured["prompt"]

    memory_manager.update_memory(delta)
    loaded = memory_manager.load_memory()
    assert "mother_name" not in loaded["identity"]
    assert "mother_meena_shrestha" not in loaded["relationships"]
    assert loaded["relationships"]["mother"]["value"] == "Merina Shrestha"


def test_format_memory_for_prompt_includes_categories_and_exact_keys():
    mem = {
        "identity": {"mother_name": {"value": "Merina Shrestha"}},
        "relationships": {"brother_ayan": {"value": "User's brother"}},
    }
    formatted = memory_manager.format_memory_for_prompt(mem)
    assert "category: identity" in formatted
    assert "mother_name: Merina Shrestha" in formatted
    assert "category: relationships" in formatted
    assert "brother_ayan: User's brother" in formatted


def test_main_declares_and_handles_delete_memory():
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert '"name": "delete_memory"' in main_src
    assert 'if name == "delete_memory":' in main_src
    assert "delete_memory(" in main_src
