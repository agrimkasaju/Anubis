# State: O.R.I.O.N Minimalist 3D Visage & Interactive Glassmorphic HUD

## Current Status
- **Active Epoch:** Epoch 20 Complete (Orion Dashboard Guided Flight Assistant, Right-Hand Layout & Dual-Ring Spherical Avatar)
- **Current Objective:** Replaced QuickSearchCard with a guided multi-turn flight/tracker/weather/web assistant docked at the top of the right-hand column above StockIntelligenceCard, wired to `actions/flight_finder.py` and `actions/flight_tracker.py` with async progress polling and a 3D dual-ring spherical Orion avatar.
- **Current Blockers:** None.
- **Runtime Environment:** Pop!_OS Linux (COSMIC Desktop, Wayland), Python 3.11, PyQt6, PyOpenGL 3.1.9, React 18 + Vite 5 + Tailwind 3.

## Component States
- `config/__init__.py`: Completed & Verified (Configured DEFAULT_GEMINI_MODEL and DEFAULT_GEMINI_LITE_MODEL to `gemini-4-neon` with low thinking level; provided `get_gemini_config` helper to inject ThinkingConfig(thinking_level="low"); preserved existing api_keys.json untouched).
- `actions/web_search.py`, `actions/code_helper.py`, `actions/screen_processor.py`: Completed & Verified (Integrated `get_gemini_config()` to dispatch requests to `gemini-4-neon` with thinking level low).
- `ui.py` (`MainWindow`, `JarvisUI`): Completed & Verified (Guarded all asynchronous resize lambdas in `changeEvent` and `resizeEvent` with `if self._hud_expanded and not self.isMaximized() and not self.isFullScreen()` checks to prevent post-collapse expansion to 820x540; implemented Wayland unmap/remap surface cycling (`hide()` -> apply geometry -> `show()`) in `set_hud_expanded(False)`, `changeEvent`, and `resizeEvent` to force `cosmic-comp` to destroy lingering 820x540 surfaces; synchronously clamped `centralWidget()` to 300x300 px; centered visage layout in both modes).
- `main.py` (`JobWatcher`): Completed & Verified (Removed automatic UI wake-up / `bring_to_front()` from background job discovery and resume compilation loop, keeping notification vocal/background only without stealing desktop focus).
- `orion_visage.py`: Completed & Verified (Updated `mouseDoubleClickEvent` to collapse directly to compact orb mode via `set_hud_expanded(False)` when double-clicked while maximized or fullscreen).
- `tests/test_ui_minimal.py`: 18/18 Passing
- `tests/test_orion_visage.py`: 8/8 Passing
- `tests/test_calendar_job_sync.py`: 3/3 Passing
- `tests/test_vitals.py`: 3/3 Passing
- `tests/test_flight_finder_and_tracker.py`: 9/9 Passing
- Entire Anubis Suite: 76/76 Passing in 8.60s
