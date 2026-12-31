# State: O.R.I.O.N Minimalist 3D Visage & Interactive Glassmorphic HUD

## Current Status
- **Active Epoch:** Epochs 26-28 Complete (SerpApi Flight Pricing API Migration, Quota Ledger, Idempotent Calendar Sync & Zero-Extension Airline Discounts)
- **Current Objective:** Replaced degraded headless Google Flights scraping with `SerpApiFlightProvider` (`google_flights` + `google_flights_calendar`, 250 free recurring searches/mo), added cross-process `FlightQuotaLedger` (`150` poll budget / `100` interactive reserve), fixed Google Calendar sync (`get_target_calendar_id()`, idempotent `calendar_event_id` patch, truthful `baggage_note`), added zero-extension verified airline discount matching (`actions/flight_discounts.py`, `FlightResultCard.tsx`, zero-credit `check_student_discounts`), removed dead legacy parsers and duplicated `do_GET` POST block, and verified live `YYC -> KTM` (`2027-09-01..2027-09-30`) via SerpApi (`PASSED` in 8.77s).
- **Current Blockers:** None. (Note: 9 desktop PyQt6/numpy/cv2/psutil test files require the desktop Python 3.11 environment and were not run in this headless dashboard `.venv`.)
- **Runtime Environment:** Pop!_OS Linux (headless dashboard `.venv` Python 3.12 + `uv`, React 18 + Vite 5 + Tailwind 3).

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
- `tests/test_noiro_mode.py`: 18/18 Passing
- Entire Anubis Suite: 153/153 Passing in 11.90s (`anubis.service` & `orion-dashboard.service` `active`; anti-repetition sampling + stream loop-breaker active; live `<LOCAL_HOST>:8080` stream verified)
