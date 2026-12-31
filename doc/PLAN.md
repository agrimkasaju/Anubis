# Plan: O.R.I.O.N Minimalist 3D Visage & Interactive Glassmorphic HUD

## Long-Running Task Specification
- **Task ID:** ANUBIS-ORION-MINIMAL-UI-2026
- **Objective:** Redesign Orion's desktop UI in `~/Downloads/Anubis` with a 3D cybernetic particle visage matching the Orion logo (`ORION_PATH_LEFT` & `ORION_PATH_RIGHT`), a frameless translucent aesthetic hiding window chrome and continuous metrics by default, an interactive click-to-reveal translucent HUD for controls (Activity Log, File Drop Zone, Command Input, Microphone Active, Window Controls), and on-demand voice/tool vitals routing.
- **Rules & Constraints:** 
  - Zero emojis in markdown files.
  - No continuous background CPU polling for vitals.
  - Native Wayland/COSMIC support with premultiplied alpha and drag-to-move disambiguation.
  - Durable task tracking in `PLAN.md`, `STATE.md`, `FINDINGS.md`, and `LEDGER.md`.

## Execution Epochs

### Epoch 1: 3D Visage Particle Engine (`orion_visage.py`)
- [x] Parse `ORION_PATH_LEFT` and `ORION_PATH_RIGHT` from `OrionLogo.tsx` / `~/.config/waybar/icons/orion.svg`.
- [x] Implement mathematical normalization, two-tier sampling (900 contour + 1,578 jittered interior), and 3D Z-curvature mapping.
- [x] Build `OrionParticleCanvas` with dual-backend support: `_GLVisageWidget` (QOpenGLWidget, GLSL 330 premultiplied alpha) and `_SoftwareVisageWidget` (vectorized QPainter fallback).
- [x] Implement pointer state machine (distinguishing drag-to-move via `startSystemMove` from click-to-toggle).
- [x] Unit test vertex generation, geometry bounds, and canvas lifecycle in isolation.

### Epoch 2: On-Demand Vitals Engine (`vitals.py` & `main.py`)
- [x] Implement `vitals.py` with `collect_system_vitals(focus)` (on-demand snapshot, zero continuous thread).
- [x] Declare `get_system_vitals` tool in `TOOL_DECLARATIONS` in `main.py`.
- [x] Implement tool execution handler returning structured telemetry for speech synthesis.
- [x] Add `vitalsUpdated` signal / `show_vitals_toast` to UI bridge for temporary floating HUD toast.

### Epoch 3: Frameless Glassmorphic HUD & Window State Machine (`ui.py`)
- [x] Configure `QSurfaceFormat` (8-bit alpha) prior to `QApplication` instantiation.
- [x] Update `MainWindow` to `FramelessWindowHint | WindowStaysOnTopHint | WA_TranslucentBackground`.
- [x] Remove legacy continuous `_left_panel` (`MetricBar` widgets) and continuous metric timers.
- [x] Build `GlassHeaderWidget` (`_ [] X`, clock) and `GlassPanelWidget` (Activity Log, File Drop Zone, Command Input, Mic Active, Fullscreen [F11]).
- [x] Build `VitalsToastOverlay` (6-second auto-fading glassmorphic toast).
- [x] Implement state machine: `COMPACT_ORB` (280x360 px, default on startup and wake word) <-> `EXPANDED_HUD` (780x540 px, revealed on visage click).

### Epoch 4: End-to-End Verification & Hardening
- [x] Run headless and live graphical tests under Wayland.
- [x] Test drag-to-move vs click-to-reveal gesture disambiguation.
- [x] Test wake word pop-up behavior (ensuring it stays in `COMPACT_ORB`).
- [x] Verify `get_system_vitals` voice tool execution and toast animation.
- [x] Audit for memory leaks, CPU consumption, and Wayland alpha artifacts.

### Epoch 5: 3D Spherical Geometry, Dark Logo Color Harmonization & Window Masking
- [x] Map Orion visage contours onto the front dome of a 3D unit sphere ($Z > 0$) in electric cyan `#59D4E6`.
- [x] Structure the background particle effect into the 3D volumetric body ($R \le 0.95$) and surface Fibonacci shell ($R \approx 1.0$) of the sphere.
- [x] Harmonize body particle colors with Orion logo background colors from dashboard (`#06090F` base, `#0A2540` / `#0B324D` cyber-navy glow).
- [x] Implement spherical differential vortex kinematics (rotation about vertical $Y$-axis with internal convective circulation; zero left-to-right sway).
- [x] Apply circular `QRegion` ellipse masking in compact mode ($300 \times 300$ px) to hide all rectangular window edges and borders, restoring rectangular layout on HUD expansion.
- [x] Validate via unit tests and graphical framebuffer captures.

### Epoch 6: Dark Mode Contrast Theming & Upload/Minimize Layout Collision Resolution
- [x] Enforce luminous high-contrast `QPalette` (`Window`: `#0b1522`, `Base`: `#08101a`, `Text`/`WindowText`: `#e0f6fc`, `Placeholder`: `#5ab8cc`, `Highlight`: `#00b4e6`) and comprehensive `QFileDialog` dark stylesheet across all standard Qt views.
- [x] Eliminate unreadable black-on-black text in standard file picker file and folder listings.
- [x] Brighten secondary HUD labels (`_file_hint`, `_date_lbl`, `sub`, file list types) to `#7ec7d8` and `#00d4ff`.
- [x] Reparent `QFileDialog` to root window (`self.window()`) and enforce post-dialog geometry retention (`setMinimumSize(700, 480)`, `resize(820, 540)`).
- [x] Remap header minimize button (`–`) to `set_hud_expanded(False)` (collapsing HUD back to compact spherical orb instead of OS taskbar minimize).
- [x] Harden `changeEvent` against Wayland modal state desynchronization using deferred timer.
- [x] Validate via unit tests (27/27 passing), restart `anubis.service`, and verify visual captures.

---

# Plan (Active): Hang-Free Feedback, True One-Way Analysis, and Flexible Month/Range Flight Discovery

## Long-Running Task Specification
- **Task ID:** ANUBIS-FLIGHT-RANGE-2026
- **Plan Source:** `.claudedocs/plan/20261201/flight_finder_and_tracker_range_implementation_plan.md`
- **Objective:** Eliminate silent hangs during flight searches/tracking, fix Google Flights one-way URL/scoring bugs and country redirect timeouts, add flexible month/multi-month range scanning with trip-duration clarification, support flexible-range autonomous tracking, and enable `"show me"` browser handoff.

## Execution Epochs

### Epoch 16: Unified Playwright Engine, True One-Way Mode, Guards & Browser Showcase (`actions/flight_finder.py`)
- [x] Consolidate duplicate scrapers into a shared warm headless Playwright runner with 90s idle auto-close.
- [x] Enforce explicit `One+way+flights+from+...` URLs and DOM ticket-type verification + accurate `_format_spoken` labeling.
- [x] Add country-to-gateway normalization (`India -> DEL`), `/travel/explore` fast-fail, CAPTCHA/anti-bot fast-abort, and 329-day booking horizon guard/clamping.
- [x] Persist recent search URLs (`data/last_flight_search.json`) and support `open_browser=True` showcase.

### Epoch 17: Flexible Month / Multi-Month Calendar Scanner & Duration Gate (`actions/flight_finder.py`)
- [x] Implement `_parse_month_bounds`, `_parse_trip_days`, cross-year rollover, and `_resolve_search_window`.
- [x] Add `<50ms` duration clarification gate when a flexible range lacks `trip_type="one_way"` and `trip_days`.
- [x] Implement 2-stage `[data-iso]` calendar scan + Stage 2 card-level verification and spoken price-band summary.

### Epoch 18: Flexible Range & True One-Way Tracking (`actions/flight_tracker.py`, `services/flight_poller.py`)
- [x] Fix candidate scoring in `flight_tracker.py` to distinguish verified one-way vs round-trip fares.
- [x] Add backward-compatible `mode="flexible"` tracking, polling, alerts, and Google Calendar deal syncing.

### Epoch 19: Progress Heartbeat, Schemas, Prompt Alignment & Verification (`main.py`, `core/prompt.txt`, `agent/`, `tests/`)
- [x] Resolve `core/prompt.txt` pre-tool speech contradiction and add flexible-range/clarification/show-me guidance.
- [x] Add `_run_with_progress_feedback` (HUD stage logging + non-intrusive `paplay` progress cue) and update `TOOL_DECLARATIONS`, `agent/planner.py`, and `agent/executor.py`.
- [x] Write comprehensive tests in `tests/test_flight_finder_and_tracker.py`, run live Playwright smoke checks, run full pytest suite, and restart `anubis.service`.

---

# Plan (Active): Orion Dashboard Guided Flight Assistant, Right-Hand Layout, and Dual-Ring Spherical Orion Avatar

## Long-Running Task Specification
- **Task ID:** ANUBIS-DASHBOARD-FLIGHT-SPHERE-2026
- **Plan Source:** `.claudedocs/plan/20261203/orion_dashboard_flight_assistant_and_sphere_implementation_plan.md`
- **Objective:** Replace `QuickSearchCard` with an intuitive, guided multi-turn conversational assistant positioned at the top of the right-hand column above `StockIntelligenceCard`, powered by Anubis's existing `flight_finder` and `flight_tracker` engines, and accompanied by a 3D spherical Orion avatar shaped by two opposite-direction diagonal rings instead of particles.

## Execution Epochs

### Epoch 20: Guided Flight Assistant, Right-Hand Layout & Dual-Ring Spherical Avatar
- [x] Phase 1: Add `flight_finder_structured`, `cancel_flight_tracker_by_id`, `list_flight_trackers_structured`, and locked atomic tracker storage.
- [x] Phase 2: Build `dashboard_assistant.py` (hybrid router, slot-filling follow-ups, async Playwright task runner, capability catalog) and wire auth-protected routes in `orion_dashboard.py`.
- [x] Phase 3: Build `orionVisagePaths.ts` and `OrionSphereAvatar.tsx` (obsidian sphere + projected cyan visage + two counter-rotating diagonal rings, zero particles).
- [x] Phase 4: Build `OrionAssistantPanel.tsx`, `FlightResultCard.tsx`, `FlightTrackersCard.tsx`, move assistant to right column above Stocks in `App.tsx`, remove `QuickSearchCard.tsx`.
- [x] Phase 5: Write backend + HTTP auth tests, run full pytest suite, build `frontend/dist`, and visually inspect desktop/mobile Playwright screenshots.

---

# Plan (Active): Noiro Abliterated Mode (Female Local Alter-Ego, Pass 1 — Phases 1–3)

## Long-Running Task Specification
- **Task ID:** ANUBIS-NOIRO-MODE-2026
- **Plan Source:** `.claudedocs/plan/20261205/noiro_abliterated_mode_implementation_plan.md`
- **Objective:** Add Noiro (Orion's female abliterated local alter-ego) across Dashboard PWA and Desktop Anubis backed by `<LOCAL_HOST>:8080` (`models/qwen_options_abliterated-Q4_K_M-imat.gguf`), with zero new pip dependencies, crimson-obsidian avatar inversion, isolated history, and strictly read-only `/search` and `/stock` support.

## Execution Epochs

### Epoch 21: Noiro Mode Pass 1 (`noiro_client.py`, Dashboard PWA & Desktop HUD)
- [x] Phase 1: Create `noiro_client.py` (`httpx`, `/no_think`, `parse_mood_and_text`, `NoiroOfflineError`) & `core/noiro_prompt.txt`, and add `launch_browser=False` option to `actions/stock_actions.py`.
- [x] Phase 2: Integrate persona switching, isolated `noiro_history`, read-only `/search` & `/stock`, and `/api/assistant/noiro/health` into `dashboard_assistant.py` and `orion_dashboard.py`.
- [x] Phase 3a: Update Dashboard React UI (`types/orion.ts`, `api/client.ts`, crimson `OrionSphereAvatar.tsx`, `OrionAssistantPanel.tsx` ORION/NOIRO toggle) and rebuild `frontend/dist`.
- [x] Phase 3b: Integrate Desktop Anubis persona toggle, crimson 3D visage shader (`orion_visage.py`), HUD theme swap (`ui.py`), and `switch_persona` tool / mic pause (`main.py`).
- [x] Phase 3c: Add `tests/test_noiro_mode.py`, run full Anubis pytest suite + Vite build + live `<LOCAL_HOST>:8080` verification.

---

# Plan (Completed): Flight Pricing API Migration & Secure Flight Discount Integration (Epochs 26-28)

## Long-Running Task Specification
- **Task ID:** ANUBIS-FLIGHT-API-DISCOUNTS-2026
- **Plan Source:** `.claudedocs/plan/20261230/flight_api_and_discounts_implementation_plan.md`
- **Objective:** Replace headless Google Flights scraping (degraded by `Sec-CH-UA: "HeadlessChrome"` and `/sgsync`) with SerpApi (`google_flights` + `google_flights_calendar`, 250 recurring free searches/month), add cross-process quota budgeting, fix Google Calendar flight sync idempotency, harden opt-in Playwright fallback, and integrate zero-extension verified airline discount matching across backend, voice, and dashboard UI.

## Execution Epochs

### Epoch 26: Flight Pricing API Provider, Quota Ledger, Tracker & Calendar Sync Hardening
- [x] Add `get_serpapi_key()` / `get_serpapi_settings()` in `memory/config_manager.py` and `actions/flight_providers.py` (`write_json_atomic`, `FlightQuotaLedger`, `SerpApiFlightProvider`, `_redact_secrets`).
- [x] Add `_CITY_AIRPORT_MAP`, `_format_exception`, `_format_baggage_summary`, hardened `_wait_for_flight_cards` (`/sgsync` & empty landing page fast-fail), provider dispatch, and dead-helper removal in `actions/flight_finder.py`.
- [x] Update `actions/flight_tracker.py` (legacy city normalization, 1-credit routine flexible polls, idempotent `calendar_event_id` + `get_target_calendar_id()` calendar sync, truthful `baggage_note`) and `services/flight_poller.py` (atomic state, quota throttling, non-spinning `quota_paused` debounce).

### Epoch 27: Secure Zero-Extension Airline Discount Integration, Assistant & Frontend
- [x] Add `actions/flight_discounts.py` (strict exact-host HTTPS allowlist + verified airline catalog) and `get_travel_prefs()` / `save_travel_prefs()` in `config/__init__.py`.
- [x] Wire zero-credit `check_student_discounts`, `student` slot extraction, and `quota` status into `dashboard_assistant.py`, `main.py`, `core/prompt.txt`, `agent/planner.py`, and remove dead duplicated POST block in `orion_dashboard.py:do_GET`.
- [x] Update `frontend/src/types/orion.ts`, `FlightResultCard.tsx`, and `FlightTrackersCard.tsx` and rebuild `frontend/dist`.

### Epoch 28: Unit & Integration Tests, Live Smoke Verification & Secret Audit
- [x] Add `tests/conftest.py`, `tests/test_flight_providers.py`, `tests/test_flight_discounts.py`, `tests/test_flight_integrations.py`, and update `tests/test_flight_finder_and_tracker.py` & `tests/test_dashboard_assistant.py`.
- [x] Verify offline suite (140 passed, 1 skipped on headless `.venv`), Vite/TypeScript production build (`npm run build` exit 0), and live 2-credit SerpApi smoke test (`YYC -> KTM` `2027-09-01..2027-09-30` PASSED in 8.77s).
