"""
Unit tests for Orion 3D Visage Particle Engine.
"""

import os
import sys
import pytest
import numpy as np
from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import Qt, QPointF
from PyQt6.QtGui import QMouseEvent, QImage, QPainter

# Ensure Anubis is on path
ANUBIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ANUBIS_DIR not in sys.path:
    sys.path.insert(0, ANUBIS_DIR)

from orion_visage import (
    generate_orion_point_cloud,
    OrionParticleCanvas,
    _GLVisageWidget,
    _SoftwareVisageWidget,
)

@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_point_cloud_generation():
    cloud = generate_orion_point_cloud()
    assert isinstance(cloud, np.ndarray)
    assert cloud.ndim == 2
    assert cloud.shape[1] == 6
    assert cloud.shape[0] > 3000  # Expect ~3,400 particles (visage + living corona)

    visage = cloud[cloud[:, 3] <= 1.0]
    corona = cloud[cloud[:, 3] >= 1.5]

    x0 = visage[:, 0]
    y0 = visage[:, 1]
    z0 = visage[:, 2]
    role = visage[:, 3]

    # Bounds check visage normalized space
    assert np.min(x0) >= -0.75
    assert np.max(x0) <= 0.75
    assert np.min(y0) >= -1.05
    assert np.max(y0) <= 1.05

    # Visage Z curvature is in front of origin
    assert np.all(z0 > 0.0)

    # Visage roles must be 0.0 (interior) or 1.0 (perimeter)
    assert set(np.unique(role)).issubset({0.0, 1.0})
    assert np.sum(role == 1.0) > 300
    assert np.sum(role == 0.0) > 1000

    # Living Corona extends behind Orion (Z < 0)
    assert len(corona) >= 800
    assert np.min(corona[:, 2]) < -0.5




def test_canvas_lifecycle_and_api(qapp):
    canvas = OrionParticleCanvas()
    assert canvas.state == "INITIALISING"

    canvas.set_state("LISTENING")
    assert canvas.state == "LISTENING"
    assert canvas._renderer.state_code == 1

    canvas.set_speaking(True)
    assert canvas.state == "SPEAKING"
    assert canvas.speaking is True
    assert canvas._renderer.state_code == 2

    canvas.set_speaking(False)
    assert canvas.speaking is False
    assert canvas.state == "IDLE"
    assert canvas._renderer.state_code == 0

    canvas.set_muted(True)
    assert canvas.muted is True
    assert canvas._renderer.state_code == 3

    canvas.set_muted(False)
    assert canvas.muted is False
    assert canvas._renderer.state_code == 0

    canvas.set_audio_level(0.85)
    assert canvas._audio_level == 0.85


def test_software_renderer_fallback(qapp):
    cloud = generate_orion_point_cloud()
    soft = _SoftwareVisageWidget(cloud)
    soft.resize(250, 300)
    assert soft.num_points == len(cloud)


def test_click_signal_emission(qapp):
    canvas = OrionParticleCanvas()
    clicked = []
    canvas.visageClicked.connect(lambda: clicked.append(True))

    # Simulate quick click
    press_event = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        QPointF(50, 50),
        QPointF(50, 50),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    canvas.mousePressEvent(press_event)

    release_event = QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease,
        QPointF(50, 50),
        QPointF(50, 50),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    canvas.mouseReleaseEvent(release_event)

    assert len(clicked) == 1


def test_drag_suppresses_click_signal(qapp):
    canvas = OrionParticleCanvas()
    clicked = []
    canvas.visageClicked.connect(lambda: clicked.append(True))

    press_event = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        QPointF(50, 50),
        QPointF(50, 50),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    move_event = QMouseEvent(
        QMouseEvent.Type.MouseMove,
        QPointF(70, 70),
        QPointF(70, 70),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    release_event = QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease,
        QPointF(70, 70),
        QPointF(70, 70),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )

    canvas.mousePressEvent(press_event)
    canvas.mouseMoveEvent(move_event)
    assert canvas._is_dragging is True
    canvas.mouseReleaseEvent(release_event)

    # Dragging must NOT trigger visageClicked
    assert len(clicked) == 0


def test_gl_widget_transparency_and_stacking(qapp):
    cloud = generate_orion_point_cloud()
    gl_widget = _GLVisageWidget(cloud)
    assert gl_widget.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True
    assert gl_widget.testAttribute(Qt.WidgetAttribute.WA_NoSystemBackground) is True
    assert gl_widget.testAttribute(Qt.WidgetAttribute.WA_AlwaysStackOnTop) is True
    assert "background: transparent" in gl_widget.styleSheet()


def test_spherical_body_containment():
    cloud = generate_orion_point_cloud()
    body_pts = cloud[cloud[:, 3] >= 1.5]
    radial_distances = np.sqrt(body_pts[:, 0]**2 + body_pts[:, 1]**2 + body_pts[:, 2]**2)
    # Strictly contained within sphere R <= 1.02
    assert np.max(radial_distances) <= 1.02
    # At zoom = 0.78, maximum screen coordinate in NDC is 1.02 * 0.78 = 0.7956 < 1.0
    assert np.max(radial_distances) * 0.78 < 0.85


def test_canvas_mouse_double_click_avoids_duplicate_visage_clicked(qapp):
    canvas = OrionParticleCanvas()
    clicked = []
    canvas.visageClicked.connect(lambda: clicked.append(True))

    pos = QPointF(150.0, 150.0)
    press_event = QMouseEvent(QMouseEvent.Type.MouseButtonPress, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    release_event = QMouseEvent(QMouseEvent.Type.MouseButtonRelease, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    dbl_click_event = QMouseEvent(QMouseEvent.Type.MouseButtonDblClick, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)

    # 1. First click
    canvas.mousePressEvent(press_event)
    canvas.mouseReleaseEvent(release_event)
    assert len(clicked) == 1

    # 2. Double click immediately following
    canvas.mousePressEvent(press_event)
    canvas.mouseDoubleClickEvent(dbl_click_event)
    assert canvas._is_double_click is True
    canvas.mouseReleaseEvent(release_event)
    # The release after double click must NOT emit a second visageClicked
    assert len(clicked) == 1
    assert canvas._is_double_click is False


def test_analyze_audio_frame_silence_and_bands():
    from core.audio_analyzer import analyze_audio_frame

    assert analyze_audio_frame(np.array([], dtype=np.float32), 24000) == (0.0, 0.0, 0.0, 0.0)
    quiet = np.full(600, 0.001, dtype=np.float32)
    assert analyze_audio_frame(quiet, 24000) == (0.0, 0.0, 0.0, 0.0)

    sr = 24000
    t = np.arange(600, dtype=np.float32) / sr

    low_wave = 0.35 * np.sin(2.0 * np.pi * 200.0 * t)
    lv_l, lo_l, mi_l, hi_l = analyze_audio_frame(low_wave, sr)
    assert 0.0 < lv_l <= 1.0
    assert lo_l > mi_l and lo_l > hi_l

    mid_wave = 0.35 * np.sin(2.0 * np.pi * 1000.0 * t)
    lv_m, lo_m, mi_m, hi_m = analyze_audio_frame(mid_wave, sr)
    assert 0.0 < lv_m <= 1.0
    assert mi_m > lo_m and mi_m > hi_m

    high_wave = 0.35 * np.sin(2.0 * np.pi * 4000.0 * t)
    lv_h, lo_h, mi_h, hi_h = analyze_audio_frame(high_wave, sr)
    assert 0.0 < lv_h <= 1.0
    assert hi_h > lo_h and hi_h > mi_h

    int16_wave = (mid_wave * 32767.0).astype(np.int16)
    lv_i, lo_i, mi_i, hi_i = analyze_audio_frame(int16_wave, sr)
    assert abs(lv_i - lv_m) < 0.02
    assert mi_i > lo_i and mi_i > hi_i


def test_main_window_state_and_mute_wire_renderer_state_code(qapp):
    from ui import MainWindow

    win = MainWindow("")
    win._apply_state("SPEAKING")
    assert win.hud._renderer.state_code == 2
    assert win.hud.speaking is True

    win._apply_state("THINKING")
    assert win.hud._renderer.state_code == 1

    win._apply_state("LISTENING")
    assert win.hud._renderer.state_code == 1

    win._apply_state("IDLE")
    assert win.hud._renderer.state_code == 0

    win._toggle_mute()
    assert win.hud._renderer.state_code == 3
    win._toggle_mute()
    assert win.hud._renderer.state_code == 1

    win._apply_audio_levels(0.7, 0.5, 0.8, 0.3)
    assert win.hud._target_audio == pytest.approx(0.7)
    assert win.hud._target_mid == pytest.approx(0.8)
    win.close()


def test_canvas_audio_bands_smoothing_and_pulse(qapp):
    canvas = OrionParticleCanvas()
    canvas.set_state("SPEAKING")
    canvas.set_audio_bands(0.9, 0.6, 0.95, 0.4)
    canvas._tick()

    assert 0.3 < canvas._audio_level < 0.6
    assert canvas._renderer.audio_mid > 0.3
    assert canvas._vocal_pulse > 0.5

    canvas.set_state("IDLE")
    for _ in range(40):
        canvas._tick()
    assert canvas._audio_level == 0.0
    assert canvas._audio_mid == 0.0


def test_software_renderer_speaking_and_personas(qapp):
    cloud = generate_orion_point_cloud()
    soft = _SoftwareVisageWidget(cloud)
    soft.resize(260, 260)

    def _render_to_array(persona: str, state_code: int, level: float) -> np.ndarray:
        soft.persona = persona
        soft.persona_val = 1.0 if persona == "noiro" else 0.0
        soft.state_code = state_code
        soft.audio_level = level
        soft.audio_low = level
        soft.audio_mid = level
        soft.audio_high = level * 0.7
        soft.vocal_pulse = level * 0.5
        img = QImage(260, 260, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        soft.render(p)
        p.end()
        ptr = img.bits()
        ptr.setsize(img.sizeInBytes())
        return np.frombuffer(ptr, dtype=np.uint8).reshape(260, 260, 4).copy()

    orion_idle = _render_to_array("orion", 0, 0.0)
    orion_speak = _render_to_array("orion", 2, 0.9)
    assert np.any(orion_idle[:, :, 3] > 0)
    assert not np.array_equal(orion_idle, orion_speak)
    # BGRA format in ARGB32 little-endian: B=0, G=1, R=2, A=3
    assert np.sum(orion_speak[:, :, 0]) > np.sum(orion_speak[:, :, 2])

    noiro_idle = _render_to_array("noiro", 0, 0.0)
    noiro_speak = _render_to_array("noiro", 2, 0.9)
    assert np.any(noiro_idle[:, :, 3] > 0)
    assert not np.array_equal(noiro_idle, noiro_speak)
    assert np.sum(noiro_speak[:, :, 2]) > np.sum(noiro_speak[:, :, 0])


def test_noiro_voice_audio_level_callback(monkeypatch):
    import sys
    import types
    from core.noiro_voice import NoiroVoiceEngine

    engine = NoiroVoiceEngine()
    monkeypatch.setattr(engine, "warmup", lambda: True)

    sr = 24000
    t = np.arange(2400, dtype=np.float32) / sr
    sine = (0.4 * np.sin(2.0 * np.pi * 1000.0 * t)).astype(np.float32)
    monkeypatch.setattr(engine, "_synthesize_chunk_pcm", lambda text, mood: (sine, sr))

    written = []

    class _DummyStream:
        def start(self): pass
        def write(self, data): written.append(len(data))
        def stop(self): pass
        def close(self): pass

    fake_sd = types.SimpleNamespace(OutputStream=lambda **kwargs: _DummyStream())
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    events = []
    engine.set_audio_level_callback(lambda lv, lo, mi, hi: events.append((lv, lo, mi, hi)))
    ok = engine.speak_streaming("Testing speech particles.")

    assert ok is True
    assert len(written) >= 2
    assert any(lv > 0.1 and mi > lo for lv, lo, mi, hi in events)
    assert events[-1] == (0.0, 0.0, 0.0, 0.0)



