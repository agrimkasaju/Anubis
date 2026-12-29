"""Lightweight per-turn/window tool loop & ping-pong guard for Anubis."""

from __future__ import annotations

import hashlib
import json
import time
from collections import deque
from typing import Any


class ToolLoopGuard:
    """Detects identical repeated tool calls and A-B-A-B ping-pong within a short window."""

    def __init__(self, window_sec: float = 20.0, max_identical: int = 2) -> None:
        self.window_sec = float(window_sec)
        self.max_identical = int(max_identical)
        self._history: deque[tuple[str, str, float]] = deque(maxlen=24)

    @staticmethod
    def _fingerprint(name: str, args: dict[str, Any] | None) -> str:
        payload = json.dumps({"name": name, "args": args or {}}, sort_keys=True, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def check(self, name: str, args: dict[str, Any] | None = None, *, now: float | None = None) -> str | None:
        """Records call and returns a corrective message if a loop/ping-pong is detected, else None."""
        ts = time.monotonic() if now is None else float(now)
        fp = self._fingerprint(name, args)

        # Prune entries outside window
        while self._history and (ts - self._history[0][2]) > self.window_sec:
            self._history.popleft()

        identical_count = sum(1 for _, prev_fp, _ in self._history if prev_fp == fp)
        if identical_count >= self.max_identical:
            return (
                f"Loop guard: '{name}' was already called {identical_count} times with the same "
                "arguments in the last few seconds. Stop repeating it and either report the result "
                "or try a different tool."
            )

        # Period-2 ping-pong detection: [..., B, A, B] + incoming A -> A-B-A-B
        if len(self._history) >= 3:
            last_3 = [entry[1] for entry in list(self._history)[-3:]]
            if last_3[0] != last_3[1] and last_3[1] == fp and last_3[0] == last_3[2]:
                return (
                    f"Loop guard: alternating ping-pong detected involving '{name}'. "
                    "Stop alternating tools and answer the user directly."
                )

        self._history.append((name, fp, ts))
        return None
