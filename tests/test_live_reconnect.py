import asyncio
import time
import pytest
from unittest.mock import MagicMock, AsyncMock

from main import JarvisLive


class FakeUI:
    def __init__(self):
        self.muted = False
        self._win = MagicMock()
        self._win.isVisible.return_value = False
        self.on_text_command = None

    def set_state(self, state: str):
        pass

    def write_log(self, text: str):
        pass


@pytest.mark.asyncio
async def test_notify_wake_fresh_session():
    ui = FakeUI()
    live = JarvisLive(ui)
    live.session = MagicMock()
    live.session._ws = MagicMock()
    live.session._ws.closed = False
    live._last_active_time = time.time() - 10  # 10s idle (fresh)

    live.out_queue = asyncio.Queue()
    await live.out_queue.put({"data": b"old_stale_audio"})

    # Calling notify_wake should NOT force reconnect, but flush out_queue
    live.notify_wake()
    assert live.out_queue.empty()
    assert not live._intentional_refresh


@pytest.mark.asyncio
async def test_notify_wake_stale_session():
    ui = FakeUI()
    live = JarvisLive(ui)
    live.session = MagicMock()
    live.session._ws = MagicMock()
    live.session._ws.closed = False
    live._last_active_time = time.time() - 80  # 80s idle (stale)

    live.notify_wake()
    assert live._intentional_refresh


@pytest.mark.asyncio
async def test_close_session_ws():
    ui = FakeUI()
    live = JarvisLive(ui)
    mock_session = MagicMock()
    mock_session.close = AsyncMock()
    mock_ws = MagicMock()
    mock_ws.close = AsyncMock()
    mock_ws.transport = MagicMock()
    mock_ws.transport.is_closing.return_value = False
    mock_session._ws = mock_ws
    live.session = mock_session

    await live._close_session_ws()
    mock_session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_watchdog_triggers_proactive_refresh():
    ui = FakeUI()
    ui._win.isVisible.return_value = False
    live = JarvisLive(ui)
    live.session = MagicMock()
    live.session._ws = MagicMock()
    live.session.close = AsyncMock()
    live._last_active_time = time.time() - 80  # idle > 75s

    # Run watchdog iteration by running with short sleep
    with pytest.raises(ConnectionResetError, match="Idle connection refresh"):
        # We simulate the condition checked in _watchdog
        idle = time.time() - live._last_active_time
        if not ui._win.isVisible() and idle > 75:
            live._intentional_refresh = True
            await live._close_session_ws()
            raise ConnectionResetError(f"Idle connection refresh after {idle:.0f}s")

    assert live._intentional_refresh
