"""Regression tests for computer_settings dangerous-action confirmation and suspend."""

import subprocess
import time

from actions import computer_settings as cs


def _reset_cs(monkeypatch, now_ref):
    cs._PENDING_CONFIRMATION.clear()
    cs._LAST_DANGEROUS_CALL_TIME = 0.0
    monkeypatch.setattr(cs, "_PYAUTOGUI", True)
    monkeypatch.setattr(cs.time, "time", lambda: now_ref[0])


def test_fast_human_confirmation_succeeds_without_double_prompt(monkeypatch):
    now = [1000.0]
    _reset_cs(monkeypatch, now)
    ran = []
    monkeypatch.setattr(cs.subprocess, "run", lambda cmd, **kw: ran.append(cmd))

    # 1. Initial shutdown call halts and asks for confirmation
    r1 = cs.computer_settings({"action": "shutdown"})
    assert r1.startswith("HALTED:")
    assert "shutdown" in cs._PENDING_CONFIRMATION

    # 2. User interrupts after 0.7s to say "yes" (faster than 1.5s debounce, >= 0.5s human delay)
    now[0] = 1000.7
    r2 = cs.computer_settings({"action": "shutdown", "confirmed": True})
    assert not r2.startswith("HALTED:")
    assert not r2.startswith("Ignored:")
    assert not r2.startswith("REJECTED:")
    assert "Done: shutdown" in r2
    assert ran
    assert cs._PENDING_CONFIRMATION == {}


def test_same_turn_self_confirmation_still_rejected(monkeypatch):
    now = [2000.0]
    _reset_cs(monkeypatch, now)
    ran = []
    monkeypatch.setattr(cs.subprocess, "run", lambda cmd, **kw: ran.append(cmd))

    r1 = cs.computer_settings({"action": "restart"})
    assert r1.startswith("HALTED:")

    now[0] = 2000.2
    r2 = cs.computer_settings({"action": "restart", "confirmed": True})
    assert r2.startswith("REJECTED:")
    assert ran == []


def test_suspend_alias_canonicalization_and_execution(monkeypatch):
    now = [3000.0]
    _reset_cs(monkeypatch, now)
    ran = []
    monkeypatch.setattr(cs, "_OS", "Linux")
    monkeypatch.setattr(cs.subprocess, "run", lambda cmd, **kw: ran.append(cmd))

    # Initial call uses "sleep", confirmation uses "suspend"
    r1 = cs.computer_settings({"action": "sleep"})
    assert r1.startswith("HALTED:")
    assert "suspend" in cs._PENDING_CONFIRMATION

    now[0] = 3001.0
    r2 = cs.computer_settings({"action": "suspend", "confirmed": True})
    assert "Done: suspend" in r2
    assert ran == [["systemctl", "suspend"]]
    assert cs._PENDING_CONFIRMATION == {}


def test_sleep_display_does_not_require_dangerous_confirmation(monkeypatch):
    now = [4000.0]
    _reset_cs(monkeypatch, now)
    ran = []
    monkeypatch.setattr(cs, "_OS", "Linux")
    monkeypatch.setattr(cs.subprocess, "run", lambda cmd, **kw: ran.append(cmd))

    r = cs.computer_settings({"action": "sleep_display"})
    assert not r.startswith("HALTED:")
    assert ran == [["xset", "dpms", "force", "off"]]


def test_cancel_suspend_clears_pending_confirmation(monkeypatch):
    now = [5000.0]
    _reset_cs(monkeypatch, now)

    r1 = cs.computer_settings({"action": "suspend"})
    assert r1.startswith("HALTED:")
    assert "suspend" in cs._PENDING_CONFIRMATION

    r2 = cs.computer_settings({"action": "cancel_suspend"})
    assert "Cancelled pending suspend" in r2
    assert cs._PENDING_CONFIRMATION == {}
