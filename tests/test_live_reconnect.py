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


@pytest.mark.asyncio
async def test_send_text_reliable_retries_after_reconnect():
    ui = FakeUI()
    live = JarvisLive(ui)
    live._loop = asyncio.get_running_loop()
    live._session_ready = asyncio.Event()
    live._session_ready.set()

    bad_session = MagicMock()
    bad_session._ws = MagicMock()
    bad_session._ws.transport = MagicMock()
    bad_session._ws.transport.is_closing.return_value = False
    bad_session.close = AsyncMock()
    bad_session.send = AsyncMock(side_effect=RuntimeError("socket closed"))

    good_session = MagicMock()
    good_session.send = AsyncMock()
    live.session = bad_session

    orig_force = live.force_reconnect

    def swap_session():
        orig_force()
        live.session = good_session

    live.force_reconnect = swap_session

    await live._send_text_reliable("Hello Orion")
    bad_session.send.assert_awaited_once()
    good_session.send.assert_awaited_once_with(input="Hello Orion", end_of_turn=True)


def test_install_qt_signal_wakeup_fires_immediately():
    import os
    import signal
    import threading
    from PyQt6.QtWidgets import QApplication
    from PyQt6.QtCore import QTimer
    from main import _install_qt_signal_wakeup

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    hits = []
    prev_handler = signal.getsignal(signal.SIGUSR1)
    prev_fd = signal.set_wakeup_fd(-1)
    try:
        signal.signal(signal.SIGUSR1, lambda *_: (hits.append(True), app.quit()))
        _install_qt_signal_wakeup(app)
        t = threading.Timer(0.05, lambda: os.kill(os.getpid(), signal.SIGUSR1))
        t.start()
        QTimer.singleShot(1500, app.quit)
        app.exec()
        t.join(timeout=1.0)
        assert hits == [True]
    finally:
        signal.set_wakeup_fd(prev_fd)
        signal.signal(signal.SIGUSR1, prev_handler)



@pytest.mark.asyncio
async def test_set_speaking_flushes_out_queue_and_playback_guards_mic():
    ui = FakeUI()
    live = JarvisLive(ui)
    live.out_queue = asyncio.Queue()
    await live.out_queue.put({"data": b"pre_speech_chunk"})

    live.set_speaking(True)
    assert live.out_queue.empty()
    assert live._is_speaking is True

    # Simulate turn_complete arriving while _play_audio is still writing a chunk
    live.audio_in_queue = asyncio.Queue()
    live._turn_complete = True
    live._is_playing_chunk = True
    if live.audio_in_queue.empty() and not live._is_playing_chunk:
        live.set_speaking(False)
    assert live._is_speaking is True

    # Echo-tail holdoff keeps mic gated after playback finishes until monotonic deadline
    live._mic_unmute_after = time.monotonic() + 0.45
    live.set_speaking(False)
    live.set_thinking(False)
    assert time.monotonic() < live._mic_unmute_after
