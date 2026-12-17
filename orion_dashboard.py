#!/usr/bin/env python3
"""
Orion Companion Dashboard (Desktop & Mobile PWA)
Auto-adapts between Desktop Command View and Mobile Touch View.
Secured via Token Authentication & Tailscale.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from fpdf import FPDF

# --- DIRECTORY & ENVIRONMENT CONFIG ---
BASE_DIR = Path(__file__).resolve().parent
CONFIG_DIR = BASE_DIR / "config"
API_KEYS_FILE = CONFIG_DIR / "api_keys.json"
ENV_FILE = BASE_DIR / ".env"

# Add Anubis and action paths to sys.path
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Load .env if present
if ENV_FILE.exists():
    try:
        for _line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip("'\""))
    except Exception:
        pass


def _load_config() -> dict:
    if API_KEYS_FILE.exists():
        try:
            return json.loads(API_KEYS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


_config = _load_config()

PORT = int(os.getenv("DASHBOARD_PORT") or _config.get("dashboard_port") or 8088)


def get_tailscale_ip() -> str:
    ip = os.getenv("TAILSCALE_IP") or _config.get("tailscale_ip")
    if ip:
        return str(ip).strip()
    if shutil.which("tailscale"):
        try:
            res = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=2)
            if res.returncode == 0:
                detected = res.stdout.strip().splitlines()[0].strip()
                if detected:
                    return detected
        except Exception:
            pass
    return ""


TAILSCALE_IP = get_tailscale_ip()
REMOTE_LLM_HOST = str(os.getenv("REMOTE_LLM_HOST") or _config.get("remote_llm_host") or "").strip()

from job_bridge import bridge
from job_history import get_job_history, remove_from_job_history, record_job_history, save_job_contacts
import job_approval
from job_approval import (
    archive_job_pdfs,
    finalize_tailored_approval,
    get_simplify_status,
    retry_simplify_upload,
    start_simplify_login_async,
)
from outreach_discovery import (
    discover_contacts_for_job,
    reprocess_cached_contacts,
    resolve_effective_location,
    OutreachDiscoveryError,
)

_CONTACTS_META_LOCK = threading.Lock()
_CONTACTS_INFLIGHT_LOCKS: dict[str, threading.Lock] = {}
_CONTACTS_REFRESH_COOLDOWN: dict[str, float] = {}
import actions.stock_actions
# Suppress opening desktop browser tabs during dashboard stock calls
actions.stock_actions.open_dashboard = lambda: None
from actions.stock_actions import get_stock_analysis, ensure_llm_connected
from actions.web_search import _ddg_search, _format_ddg
from or_client import client
from actions.flight_tracker import (
    cancel_flight_tracker,
    cancel_flight_tracker_by_id,
    list_flight_trackers_structured,
)
from dashboard_assistant import (
    MAX_MESSAGE_LEN,
    get_capabilities_payload,
    get_poll_status,
    get_task_status,
    handle_chat as handle_assistant_chat,
    reset_session as reset_assistant_session,
    start_poll_trackers_task,
)
from noiro_client import noiro_client
from core.noiro_voice import noiro_voice


def get_or_create_token() -> str:
    """Retrieves token from .env or config/api_keys.json, or generates a persistent random one."""
    token = os.getenv("DASHBOARD_TOKEN") or _config.get("dashboard_token")
    if token:
        return str(token).strip()

    token = secrets.token_hex(8)
    _config["dashboard_token"] = token
    try:
        API_KEYS_FILE.write_text(json.dumps(_config, indent=4), encoding="utf-8")
        print(f"[Dashboard] 🔑 Generated new dashboard token: {token}")
    except Exception as e:
        print(f"[Dashboard] ⚠️ Failed to persist token: {e}")

    return token


AUTH_TOKEN = get_or_create_token()


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en" class="dark">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
  <title>Orion Companion Dashboard</title>
  <meta name="theme-color" content="#09090b">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <link rel="icon" type="image/svg+xml" href="/favicon.svg">
  <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
  <link rel="manifest" href="/manifest.webmanifest">
  <script src="https://cdn.tailwindcss.com"></script>
  <script>
    tailwind.config = {
      darkMode: 'class',
      theme: {
        extend: {
          colors: {
            brand: '#00d4ff',
            surface: '#12151e',
            panel: '#181b26',
            bordercol: '#232736'
          }
        }
      }
    }
  </script>
  <style>
    body {
      background-color: #09090b;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      padding-top: env(safe-area-inset-top);
      padding-bottom: env(safe-area-inset-bottom);
    }
    .custom-scroll::-webkit-scrollbar { width: 4px; height: 4px; }
    .custom-scroll::-webkit-scrollbar-thumb { background: #27272a; border-radius: 4px; }
  </style>
</head>
<body class="text-zinc-100 min-h-screen flex flex-col selection:bg-cyan-500 selection:text-black">

  <!-- TOP HEADER -->
  <header class="border-b border-zinc-800 bg-zinc-950/80 backdrop-blur sticky top-0 z-50 px-4 py-3">
    <div class="max-w-6xl mx-auto flex items-center justify-between">
      <div class="flex items-center space-x-3">
        <img src="/favicon.svg" alt="Orion Logo" class="w-7 h-7 drop-shadow-[0_0_8px_rgba(6,182,212,0.6)]" />
        <span class="font-bold tracking-wider text-sm md:text-base text-zinc-100 uppercase">ORION <span class="text-cyan-400 font-mono">DASHBOARD</span></span>
      </div>

      <div class="flex items-center space-x-2">
        <span id="device-badge" class="hidden sm:inline-block px-2.5 py-0.5 text-xs font-medium rounded-full bg-zinc-800 text-zinc-400 border border-zinc-700">
          Auto View
        </span>
        <button onclick="refreshAll()" class="px-2.5 py-1 text-xs rounded-lg bg-zinc-800 hover:bg-zinc-700 text-zinc-300 transition">
          🔄 Refresh
        </button>
      </div>
    </div>
  </header>

  <!-- MAIN CONTAINER (Auto Responsive Grid: 1 col on mobile, 2 cols on desktop) -->
  <main class="max-w-6xl mx-auto w-full p-4 md:p-6 flex-1 grid grid-cols-1 md:grid-cols-12 gap-6">

    <!-- LEFT COLUMN (7 Cols on Desktop): Job Bridge & Job Search Pipeline -->
    <div class="md:col-span-7 flex flex-col space-y-6">

      <!-- CARD 1: PENDING JOB APPLICATION BRIDGE -->
      <section id="job-card" class="bg-zinc-900/90 border border-zinc-800 rounded-2xl p-5 shadow-lg relative overflow-hidden transition-all duration-300">
        <div class="flex items-center justify-between pb-3 border-b border-zinc-800/80">
          <div class="flex items-center space-x-2">
            <span class="text-lg">⚡</span>
            <h2 class="text-sm font-semibold tracking-wider text-zinc-300 uppercase">Job Application Bridge</h2>
          </div>
          <span id="bridge-status-pill" class="text-xs px-2.5 py-0.5 rounded-full bg-zinc-800 text-zinc-400">Polling...</span>
        </div>

        <!-- Empty State -->
        <div id="job-empty-state" class="py-8 text-center">
          <p class="text-zinc-500 text-sm">No pending job applications waiting for approval.</p>
          <p class="text-zinc-600 text-xs mt-1">When the framework compiles an application, review actions will appear here.</p>
        </div>

        <!-- Batch State (Multi-Candidate Screening) -->
        <div id="job-batch-state" class="hidden pt-3 space-y-3">
          <div class="flex items-center justify-between bg-zinc-950/70 border border-zinc-800/80 rounded-xl px-3 py-2 text-xs">
            <div class="flex items-center space-x-2">
              <span class="text-cyan-400 font-semibold" id="batch-count-label">10 Listings</span>
              <span class="text-zinc-500">· Ready to screen</span>
            </div>
            <button onclick="skipAllCandidates()" class="px-2.5 py-1 rounded-lg bg-zinc-800 hover:bg-zinc-700 text-zinc-400 hover:text-zinc-200 text-[11px] font-medium transition">
              ↻ Skip All & Load Next
            </button>
          </div>

          <div id="job-candidates-list" class="space-y-2 max-h-[480px] overflow-y-auto pr-1">
            <!-- Populated dynamically via JS -->
          </div>
        </div>

        <!-- Pending State (Single Application Review) -->
        <div id="job-pending-state" class="hidden pt-4 space-y-4">
          <div id="job-card-header" class="bg-amber-500/10 border border-amber-500/20 rounded-xl p-3.5 transition-colors">
            <div id="job-stage-badge" class="text-xs font-mono uppercase tracking-wider text-amber-400 font-semibold">Ready for Review</div>
            <h3 id="job-title" class="text-lg font-bold text-white mt-0.5">Software Engineer</h3>
            <div id="job-company" class="text-sm font-medium text-zinc-300">Company Name</div>
            <a id="job-link" href="#" target="_blank" class="inline-block mt-2 text-xs text-cyan-400 underline hover:text-cyan-300">
              Open Job Posting ↗
            </a>
          </div>

          <!-- Tailored Application Documents (PDF Download / Preview) -->
          <div id="job-pdf-docs" class="space-y-1.5">
            <div class="flex items-center justify-between">
              <div class="text-[11px] font-semibold text-zinc-400 uppercase tracking-wider">Generated Application Documents</div>
              <button id="job-btn-save-copy" type="button" onclick="saveJobCopy()" class="px-2.5 py-1 rounded-lg bg-zinc-950 hover:bg-cyan-950/60 text-cyan-300 border border-cyan-500/40 text-[11px] font-medium transition">
                Save Copy
              </button>
            </div>
            <div class="grid grid-cols-3 gap-2 text-xs">
              <a id="pdf-resume-link" href="#" target="_blank" class="py-2.5 px-2 bg-zinc-950 hover:bg-zinc-800 text-zinc-200 font-medium rounded-xl text-center border border-zinc-800 hover:border-cyan-500/50 transition flex items-center justify-center space-x-1 shadow-sm">
                <span>📄</span>
                <span class="truncate">Resume</span>
              </a>
              <a id="pdf-cl-link" href="#" target="_blank" class="py-2.5 px-2 bg-zinc-950 hover:bg-zinc-800 text-zinc-200 font-medium rounded-xl text-center border border-zinc-800 hover:border-cyan-500/50 transition flex items-center justify-center space-x-1 shadow-sm">
                <span>✉️</span>
                <span class="truncate">Cover Letter</span>
              </a>
              <a id="pdf-combined-link" href="#" target="_blank" class="py-2.5 px-2 bg-zinc-950 hover:bg-zinc-800 text-cyan-300 font-medium rounded-xl text-center border border-cyan-500/40 hover:border-cyan-400 transition flex items-center justify-center space-x-1 shadow-sm">
                <span>📑</span>
                <span class="truncate">Combined</span>
              </a>
            </div>
          </div>

          <div class="grid grid-cols-2 gap-3 pt-1">
            <button id="job-btn-approve" onclick="resolveJob(true)" class="w-full py-3 px-4 bg-emerald-600 hover:bg-emerald-500 active:scale-95 text-white font-semibold rounded-xl text-sm transition shadow-lg shadow-emerald-950/40">
              ✅ Approve & Open
            </button>
            <button id="job-btn-skip" onclick="resolveJob(false)" class="w-full py-3 px-4 bg-zinc-800 hover:bg-rose-950/40 hover:text-rose-400 active:scale-95 text-zinc-400 font-medium rounded-xl text-sm transition border border-zinc-700">
              ✕ Skip Job
            </button>
          </div>
          <p id="job-tip" class="text-center text-xs text-zinc-500 hidden md:block">Tip: You can also use Orion's voice command to approve or skip.</p>
        </div>
      </section>

      <!-- CARD 2: AI JOB SEARCH PIPELINE (HEADLESS / NO TERMINAL) -->
      <section class="bg-zinc-900/90 border border-zinc-800 rounded-2xl p-5 shadow-lg space-y-4">
        <div class="flex items-center justify-between pb-3 border-b border-zinc-800/80">
          <div class="flex items-center space-x-2">
            <span class="text-lg">🚀</span>
            <h2 class="text-sm font-semibold tracking-wider text-zinc-300 uppercase">AI Job Search Pipeline</h2>
          </div>
          <span id="pipeline-status-badge" class="text-xs px-2.5 py-0.5 rounded-full bg-zinc-800 text-zinc-400">● Idle</span>
        </div>

        <!-- Mode Toggle -->
        <div class="grid grid-cols-2 p-1 bg-zinc-950 border border-zinc-800 rounded-xl text-xs font-medium">
          <button id="tab-scrape" onclick="switchJobMode('scrape')" class="py-2 rounded-lg bg-zinc-800 text-white font-semibold transition">
            🌐 Auto-Scrape (Simplify)
          </button>
          <button id="tab-manual" onclick="switchJobMode('manual')" class="py-2 rounded-lg text-zinc-400 hover:text-zinc-200 transition">
            🔗 Manual URL
          </button>
        </div>

        <!-- Mode: Auto-Scrape -->
        <div id="pane-scrape" class="space-y-3">
          <p class="text-xs text-zinc-400 leading-relaxed">
            Scrapes fresh unapplied postings from Simplify (30-min feed), drafts tailored CV & Cover Letters in the background, and queues them above for review.
          </p>

          <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <div class="space-y-1">
              <label class="text-[11px] font-semibold text-zinc-400 uppercase tracking-wider">Season</label>
              <select id="select-job-seasons" class="w-full px-3 py-2 bg-zinc-950 border border-zinc-800 rounded-xl text-xs text-zinc-200 focus:outline-none focus:border-cyan-500">
                <option value="all">All Seasons</option>
                <option value="summer">Summer Only</option>
                <option value="winter">Winter Only</option>
                <option value="fall">Fall Only</option>
                <option value="fall,winter">Fall & Winter</option>
              </select>
            </div>

            <div class="space-y-1">
              <label class="text-[11px] font-semibold text-zinc-400 uppercase tracking-wider">Location</label>
              <select id="select-job-locations" class="w-full px-3 py-2 bg-zinc-950 border border-zinc-800 rounded-xl text-xs text-zinc-200 focus:outline-none focus:border-cyan-500">
                <option value="all">All Locations</option>
                <option value="canada">Canada Only</option>
                <option value="us">United States Only</option>
                <option value="canada,us">Canada & US</option>
                <option value="remote">Remote Only</option>
              </select>
            </div>

            <div class="space-y-1">
              <label class="text-[11px] font-semibold text-zinc-400 uppercase tracking-wider">Role Domain</label>
              <select id="select-job-roles" class="w-full px-3 py-2 bg-zinc-950 border border-zinc-800 rounded-xl text-xs text-zinc-200 focus:outline-none focus:border-cyan-500">
                <option value="all">All Tech Roles</option>
                <option value="software">Software / SWE</option>
                <option value="hardware">Hardware / Firmware</option>
                <option value="ai">AI / ML / Data</option>
              </select>
            </div>
          </div>

          <button onclick="startPipeline('scrape')" class="w-full py-2.5 bg-cyan-600 hover:bg-cyan-500 active:scale-95 text-white font-semibold rounded-xl text-sm transition shadow-lg shadow-cyan-950/30">
            Launch Auto-Scrape Session
          </button>
        </div>

        <!-- Mode: Manual URL -->
        <div id="pane-manual" class="hidden space-y-3">
          <input id="input-job-url" type="url" placeholder="Job Posting URL (LinkedIn, Greenhouse, etc.)..." class="w-full px-3.5 py-2.5 bg-zinc-950 border border-zinc-800 rounded-xl text-sm text-zinc-100 placeholder-zinc-600 focus:outline-none focus:border-cyan-500">
          <div class="grid grid-cols-2 gap-2">
            <input id="input-job-comp" type="text" placeholder="Company (optional)" class="w-full px-3 py-2 bg-zinc-950 border border-zinc-800 rounded-xl text-xs text-zinc-100 placeholder-zinc-600 focus:outline-none focus:border-cyan-500">
            <input id="input-job-title" type="text" placeholder="Role Title (optional)" class="w-full px-3 py-2 bg-zinc-950 border border-zinc-800 rounded-xl text-xs text-zinc-100 placeholder-zinc-600 focus:outline-none focus:border-cyan-500">
          </div>
          <button onclick="startPipeline('manual')" class="w-full py-2.5 bg-cyan-600 hover:bg-cyan-500 active:scale-95 text-white font-semibold rounded-xl text-sm transition">
            Tailor Application for URL
          </button>
        </div>

        <!-- Live Progress Status Display -->
        <div id="pipeline-progress-box" class="hidden bg-zinc-950 border border-zinc-800 rounded-xl p-3.5 space-y-2">
          <div class="flex items-center justify-between text-xs">
            <span id="pipeline-progress-text" class="text-zinc-300 font-medium truncate">Processing...</span>
            <span id="pipeline-progress-num" class="font-mono text-cyan-400 text-[11px]"></span>
          </div>
          <div id="pipeline-current-job" class="text-xs text-zinc-400 font-mono truncate"></div>
          <button id="btn-pipeline-stop" onclick="stopPipeline()" class="w-full py-1 text-xs text-rose-400 hover:text-rose-300 border border-rose-950/60 bg-rose-950/20 rounded-lg transition mt-1">
            ⏹ Stop Background Pipeline
          </button>
        </div>
      </section>

      <!-- CARD 3: QUICK WEB SEARCH -->
      <section class="bg-zinc-900/90 border border-zinc-800 rounded-2xl p-5 shadow-lg space-y-4">
        <div class="flex items-center space-x-2 pb-3 border-b border-zinc-800/80">
          <span class="text-lg">🔍</span>
          <h2 class="text-sm font-semibold tracking-wider text-zinc-300 uppercase">Orion Quick Search</h2>
        </div>

        <div class="flex space-x-2">
          <input id="search-query" type="text" placeholder="Ask Orion or search the live web..." onkeydown="if(event.key==='Enter') executeSearch()" class="flex-1 px-3.5 py-2.5 bg-zinc-950 border border-zinc-800 rounded-xl text-sm text-zinc-100 placeholder-zinc-600 focus:outline-none focus:border-cyan-500">
          <button onclick="executeSearch()" class="px-5 py-2.5 bg-zinc-800 hover:bg-zinc-700 text-white font-semibold rounded-xl text-sm transition">
            Search
          </button>
        </div>

        <div id="search-result" class="hidden text-xs bg-zinc-950/80 border border-zinc-800/80 rounded-xl p-3.5 max-h-56 overflow-y-auto custom-scroll text-zinc-300 whitespace-pre-wrap leading-relaxed"></div>
      </section>

    </div>

    <!-- RIGHT COLUMN (5 Cols on Desktop): Stock Intelligence & Local LLM Status -->
    <div class="md:col-span-5 flex flex-col space-y-6">

      <!-- CARD 4: STOCK INTELLIGENCE -->
      <section class="bg-zinc-900/90 border border-zinc-800 rounded-2xl p-5 shadow-lg space-y-4">
        <div class="flex items-center justify-between pb-3 border-b border-zinc-800/80">
          <div class="flex items-center space-x-2">
            <span class="text-lg">📈</span>
            <h2 class="text-sm font-semibold tracking-wider text-zinc-300 uppercase">Stock Intelligence</h2>
          </div>
          <span class="text-[10px] text-zinc-400 font-mono">Auto connect-llm</span>
        </div>

        <div id="stock-recent-pills" class="flex flex-wrap gap-1.5 text-xs hidden"></div>

        <div class="flex space-x-2">
          <input id="stock-ticker" type="text" placeholder="Ticker (e.g. NVDA, AAPL)" uppercase onkeydown="if(event.key==='Enter') executeStock()" class="flex-1 px-3.5 py-2.5 bg-zinc-950 border border-zinc-800 rounded-xl text-sm font-mono uppercase text-zinc-100 placeholder-zinc-600 focus:outline-none focus:border-cyan-500">
          <button onclick="executeStock()" class="px-5 py-2.5 bg-cyan-600 hover:bg-cyan-500 text-white font-semibold rounded-xl text-sm transition shadow-lg shadow-cyan-950/30">
            Analyze
          </button>
        </div>

        <!-- Stock Loading Spinner -->
        <div id="stock-loading" class="hidden py-6 text-center space-y-2">
          <div class="w-6 h-6 border-2 border-cyan-500 border-t-transparent rounded-full animate-spin mx-auto"></div>
          <p class="text-xs text-zinc-400 font-mono">Connecting local-LLM & evaluating...</p>
        </div>

        <!-- Stock Result Display -->
        <div id="stock-result-card" class="hidden space-y-3">
          <div class="bg-zinc-950 border border-zinc-800 rounded-xl p-4 space-y-2">
            <div class="flex items-center justify-between">
              <span id="res-ticker" class="text-xl font-bold font-mono text-white">NVDA</span>
              <div class="flex items-center space-x-2">
                <span id="res-stance-badge" class="px-2.5 py-1 text-xs font-bold rounded-lg uppercase tracking-wider bg-emerald-500/20 text-emerald-400 border border-emerald-500/30">BULLISH</span>
                <button id="btn-share-stock" onclick="shareStockPDF()" title="Download & Share PDF Report (0% IP/Port Leak)" class="px-2.5 py-1 bg-cyan-950/80 hover:bg-cyan-900/80 active:bg-cyan-800 text-cyan-300 hover:text-white border border-cyan-700/80 rounded-lg text-xs font-medium flex items-center space-x-1.5 transition active:scale-95 shadow-sm">
                  <svg class="w-3.5 h-3.5 text-cyan-400" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 10v6m0 0l-3-3m3 3l3-3m2 8H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z"/></svg>
                  <span>Share PDF</span>
                </button>
              </div>
            </div>
            <div class="flex items-baseline space-x-2">
              <span id="res-price" class="text-2xl font-bold text-white">$124.50</span>
              <span id="res-session-badge" class="hidden text-xs font-semibold px-2 py-0.5 rounded bg-amber-500/20 text-amber-300 border border-amber-500/30">AH</span>
              <span id="res-range" class="text-xs text-zinc-400 font-mono">2-Wk: $115.00 - $128.00</span>
            </div>
            <div id="res-news-call" class="text-xs text-zinc-400 border-t border-zinc-800/80 pt-2 mt-2">
              Local LLM News Stance: Neutral
            </div>
          </div>

          <!-- Candlestick Chart Display -->
          <div id="chart-container" class="bg-zinc-950 border border-zinc-800 rounded-xl p-3 space-y-2 hidden">
            <div class="text-[11px] font-semibold text-zinc-400 uppercase tracking-wider flex items-center justify-between">
              <span>📊 14-Day Candlestick Action</span>
              <span class="text-[10px] text-cyan-400 font-mono">Synced</span>
            </div>
            <img id="res-chart" src="" alt="Candlestick Chart" class="w-full rounded-lg border border-zinc-800 bg-zinc-900/60 object-contain">
          </div>

          <!-- Full Raw Analysis Toggle -->
          <details class="text-xs bg-zinc-950/50 border border-zinc-800 rounded-xl p-3">
            <summary class="cursor-pointer font-medium text-zinc-400 hover:text-zinc-200">View Full Quantitative Breakdown</summary>
            <div id="res-full-analysis" class="mt-2 text-zinc-400 whitespace-pre-wrap font-mono text-[11px] max-h-60 overflow-y-auto custom-scroll pt-2 border-t border-zinc-800"></div>
          </details>

          <!-- AI Thinking Process & DDG Data Lineage Toggle -->
          <details id="think-container" class="text-xs bg-zinc-950/50 border border-zinc-800 rounded-xl p-3 hidden">
            <summary class="cursor-pointer font-medium text-cyan-400 hover:text-cyan-300">View AI Thinking Process & DDG Data Lineage</summary>
            <div id="res-thinking" class="mt-2 text-zinc-400 whitespace-pre-wrap font-mono text-[11px] max-h-60 overflow-y-auto custom-scroll pt-2 border-t border-zinc-800"></div>
          </details>

          <a id="stock-desktop-link" href="#" target="_blank" onclick="this.href=window.location.protocol+'//'+window.location.hostname+':8000'" class="block text-center py-2 bg-zinc-800 hover:bg-zinc-700 text-zinc-300 rounded-xl text-xs transition">
            Open Full Desktop Dashboard (Port 8000) ↗
          </a>
        </div>
      </section>

      <!-- SYSTEM STATUS FOOTER CARD -->
      <section class="bg-zinc-900/60 border border-zinc-800/80 rounded-2xl p-4 text-xs text-zinc-400 space-y-2">
        <div class="font-semibold uppercase tracking-wider text-[11px] text-zinc-500">System Link</div>
        <div class="flex items-center justify-between">
          <span>Tailscale Address:</span>
          <span class="font-mono text-zinc-300">__TAILSCALE_ADDR__</span>
        </div>
        <div class="flex items-center justify-between">
          <span>Local LLM Remote:</span>
          <span class="font-mono text-emerald-400">__REMOTE_LLM_HOST__</span>
        </div>
      </section>

    </div>

  </main>

  <script>
    // Token extraction & storage
    const urlParams = new URLSearchParams(window.location.search);
    let token = urlParams.get('token') || localStorage.getItem('orion_token') || '';
    if (urlParams.get('token')) {
      localStorage.setItem('orion_token', urlParams.get('token'));
      const cleanUrl = window.location.protocol + "//" + window.location.host + window.location.pathname;
      window.history.replaceState({}, document.title, cleanUrl);
    }

    if (!token) {
      setTimeout(() => {
        const input = prompt("🔐 Orion Dashboard Authentication\nPlease enter your token:");
        if (input && input.trim()) {
          localStorage.setItem('orion_token', input.trim());
          token = input.trim();
          window.location.reload();
        }
      }, 300);
    }

    function authHeader() {
      return token ? { 'Authorization': 'Bearer ' + token } : {};
    }

    // Auto layout badge indicator
    function updateDeviceBadge() {
      const badge = document.getElementById('device-badge');
      if (window.innerWidth >= 768) {
        badge.innerText = '🖥️ Desktop Command View';
      } else {
        badge.innerText = '📱 Mobile Touch View';
      }
    }
    window.addEventListener('resize', updateDeviceBadge);
    updateDeviceBadge();


    // Mode switch for Job Search
    let currentJobMode = 'scrape';
    function switchJobMode(mode) {
      currentJobMode = mode;
      const tabScrape = document.getElementById('tab-scrape');
      const tabManual = document.getElementById('tab-manual');
      const paneScrape = document.getElementById('pane-scrape');
      const paneManual = document.getElementById('pane-manual');

      if (mode === 'scrape') {
        tabScrape.className = 'py-2 rounded-lg bg-zinc-800 text-white font-semibold transition';
        tabManual.className = 'py-2 rounded-lg text-zinc-400 hover:text-zinc-200 transition';
        paneScrape.classList.remove('hidden');
        paneManual.classList.add('hidden');
      } else {
        tabManual.className = 'py-2 rounded-lg bg-zinc-800 text-white font-semibold transition';
        tabScrape.className = 'py-2 rounded-lg text-zinc-400 hover:text-zinc-200 transition';
        paneManual.classList.remove('hidden');
        paneScrape.classList.add('hidden');
      }
    }

    // Launch Background Pipeline (No Terminal)
    async function startPipeline(mode) {
      let payload = { mode: mode };
      if (mode === 'manual') {
        const url = document.getElementById('input-job-url').value.trim();
        if (!url) {
          alert('Please enter a job posting URL.');
          return;
        }
        payload.url = url;
        payload.company = document.getElementById('input-job-comp').value.trim();
        payload.title = document.getElementById('input-job-title').value.trim();
      } else if (mode === 'scrape') {
        const seasonEl = document.getElementById('select-job-seasons');
        if (seasonEl) {
          payload.seasons = seasonEl.value;
        }
        const locEl = document.getElementById('select-job-locations');
        if (locEl) {
          payload.locations = locEl.value;
        }
        const roleEl = document.getElementById('select-job-roles');
        if (roleEl) {
          payload.roles = roleEl.value;
        }
      }

      try {
        const res = await fetch('/api/job/start', {
          method: 'POST',
          headers: { ...authHeader(), 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const d = await res.json();
        pollPipelineStatus();
      } catch (err) {
        alert("Failed to start pipeline: " + err);
      }
    }

    // Stop Background Pipeline
    async function stopPipeline() {
      try {
        await fetch('/api/job/stop', { method: 'POST', headers: authHeader() });
        pollPipelineStatus();
      } catch (err) {}
    }

    // Poll Pipeline Status
    async function pollPipelineStatus() {
      try {
        const res = await fetch('/api/job/status', { headers: authHeader() });
        const d = await res.json();
        const badge = document.getElementById('pipeline-status-badge');
        const box = document.getElementById('pipeline-progress-box');
        const textEl = document.getElementById('pipeline-progress-text');
        const numEl = document.getElementById('pipeline-progress-num');
        const jobEl = document.getElementById('pipeline-current-job');
        const stopBtn = document.getElementById('btn-pipeline-stop');

        if (d && d.running) {
          badge.innerText = '● Running';
          badge.className = 'text-xs px-2.5 py-0.5 rounded-full bg-cyan-500/20 text-cyan-400 border border-cyan-500/30 animate-pulse font-medium';
          box.classList.remove('hidden');
          textEl.innerText = d.status_text || 'Working...';
          numEl.innerText = d.progress || '';
          jobEl.innerText = d.current_job || '';
          if (stopBtn) stopBtn.classList.remove('hidden');
        } else {
          badge.innerText = '● Idle';
          badge.className = 'text-xs px-2.5 py-0.5 rounded-full bg-zinc-800 text-zinc-400';
          if (d && d.status_text && d.status_text !== 'Idle') {
            box.classList.remove('hidden');
            textEl.innerText = d.status_text;
            numEl.innerText = '';
            jobEl.innerText = '';
            if (stopBtn) stopBtn.classList.add('hidden');
          } else {
            box.classList.add('hidden');
          }
        }
      } catch (err) {}
    }

    function escapeHtml(str) {
      if (!str) return '';
      return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    async function selectCandidate(jobKey) {
      try {
        const btn = document.getElementById(`btn-tailor-${jobKey}`);
        if (btn) {
          btn.innerHTML = `<span class="animate-spin inline-block mr-1">↻</span> Tailoring...`;
          btn.disabled = true;
        }
        const res = await fetch('/api/job/select', {
          method: 'POST',
          headers: { ...authHeader(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ job_key: jobKey })
        });
        const out = await res.json();
        if (!res.ok) {
          alert(out.error || "Failed to select candidate");
        }
        pollJobBridge();
      } catch (err) {
        alert("Error selecting candidate: " + err);
      }
    }

    async function skipCandidate(jobKey) {
      try {
        const row = document.getElementById(`candidate-row-${jobKey}`);
        if (row) {
          row.style.opacity = '0.2';
          row.style.pointerEvents = 'none';
        }
        await fetch('/api/job/skip', {
          method: 'POST',
          headers: { ...authHeader(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ job_key: jobKey })
        });
        pollJobBridge();
      } catch (err) {
        console.error("Error skipping candidate:", err);
      }
    }

    async function skipAllCandidates() {
      if (!confirm("Skip all remaining candidate listings in this batch?")) return;
      try {
        await fetch('/api/job/skip', {
          method: 'POST',
          headers: { ...authHeader(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ skip_all: true })
        });
        pollJobBridge();
      } catch (err) {
        console.error("Error skipping batch:", err);
      }
    }

    // Polling Job Bridge
    async function pollJobBridge() {
      try {
        const res = await fetch('/api/job/pending', { headers: authHeader() });
        if (res.status === 401) {
          document.getElementById('bridge-status-pill').innerText = '🔒 Auth Required';
          return;
        }
        const data = await res.json();
        const pill = document.getElementById('bridge-status-pill');
        const emptyState = document.getElementById('job-empty-state');
        const batchState = document.getElementById('job-batch-state');
        const pendingState = document.getElementById('job-pending-state');

        if (data && data.pending) {
          if (data.stage === 'screen_batch') {
            emptyState.classList.add('hidden');
            pendingState.classList.add('hidden');
            batchState.classList.remove('hidden');

            const candidates = data.candidates || [];
            const isTailoring = (data.status === 'selected' || (data.tailoring_status && data.tailoring_status.running));
            const selectedKey = data.selected_key;

            const activeModel = data.tailoring_status?.model || 'AI Model';
            pill.innerText = isTailoring ? `● Tailoring with ${activeModel}...` : `● ${candidates.length} Candidate${candidates.length === 1 ? '' : 's'}`;
            pill.className = isTailoring
              ? 'text-xs px-2.5 py-0.5 rounded-full bg-cyan-500/20 text-cyan-300 border border-cyan-500/40 font-semibold animate-pulse'
              : 'text-xs px-2.5 py-0.5 rounded-full bg-cyan-500/20 text-cyan-400 border border-cyan-500/30 font-semibold';
            const countLabel = document.getElementById('batch-count-label');
            if (countLabel) {
              countLabel.innerText = isTailoring
                ? (data.tailoring_status?.status_text || 'Thinking & Tailoring...')
                : `${candidates.length} Listing${candidates.length === 1 ? '' : 's'}`;
            }

            const listEl = document.getElementById('job-candidates-list');
            listEl.innerHTML = candidates.map((c, i) => {
              const ageDays = typeof c.age_days === 'number' ? c.age_days : 999;
              let badgeColor = 'bg-zinc-800 text-zinc-400 border-zinc-700';
              if (ageDays <= 3) {
                badgeColor = 'bg-emerald-500/20 text-emerald-400 border-emerald-500/30';
              } else if (ageDays <= 10) {
                badgeColor = 'bg-amber-500/20 text-amber-400 border-amber-500/30';
              }

              const safeKey = escapeHtml(c.job_key || `${c.company}_${c.title}`);
              const safeCompany = escapeHtml(c.company || 'Unknown');
              const safeTitle = escapeHtml(c.title || 'Unknown Role');
              const safeLoc = escapeHtml(c.location || 'Remote/Anywhere');
              const safeDate = escapeHtml(c.date_display || '');
              const safeAge = escapeHtml(c.age_label || 'Recent');
              const url = c.url || '#';

              const isThisTailoring = isTailoring && (safeKey === selectedKey);
              const tailorBtn = isThisTailoring
                ? `<button disabled class="px-3 py-1.5 rounded-lg bg-cyan-700/80 text-cyan-200 font-semibold text-xs flex items-center space-x-1 cursor-wait shadow-sm"><span class="animate-spin inline-block mr-1">↻</span><span>Tailoring...</span></button>`
                : `<button id="btn-tailor-${safeKey}" onclick="selectCandidate('${safeKey}')" ${isTailoring ? 'disabled' : ''} class="px-3 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 active:scale-95 text-white font-semibold text-xs transition shadow-sm flex items-center space-x-1 disabled:opacity-40 disabled:cursor-not-allowed"><span>⚡</span><span>Tailor</span></button>`;
              const skipBtn = `<button onclick="skipCandidate('${safeKey}')" ${isTailoring ? 'disabled' : ''} title="Skip this job" class="px-2.5 py-1.5 rounded-lg bg-zinc-800/80 hover:bg-rose-950/40 text-zinc-400 hover:text-rose-400 text-xs border border-zinc-700/60 transition disabled:opacity-40 disabled:cursor-not-allowed">✕</button>`;

              return `
                <div id="candidate-row-${safeKey}" class="p-3 ${isThisTailoring ? 'bg-cyan-950/40 border-cyan-500/50' : 'bg-zinc-950/70 hover:bg-zinc-950 border-zinc-800/80 hover:border-zinc-700'} border rounded-xl transition flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                  <div class="flex items-start sm:items-center space-x-3 min-w-0">
                    <span class="w-6 h-6 rounded-md bg-zinc-800 text-zinc-300 font-mono text-xs flex items-center justify-center font-bold shrink-0">#${c.index || (i + 1)}</span>
                    <div class="min-w-0">
                      <div class="flex items-center space-x-2 flex-wrap">
                        <span class="font-bold text-sm text-white truncate max-w-[260px]">${safeTitle}</span>
                        <span class="px-2 py-0.5 rounded-full text-[10px] font-semibold border ${badgeColor} whitespace-nowrap">${safeAge}</span>
                        ${safeDate ? `<span class="text-[10px] text-zinc-500 hidden md:inline">(${safeDate})</span>` : ''}
                      </div>
                      <div class="text-xs text-zinc-400 flex items-center space-x-1.5 mt-0.5">
                        <span class="text-zinc-300 font-medium">${safeCompany}</span>
                        <span class="text-zinc-600">·</span>
                        <span class="text-zinc-500 truncate max-w-[180px]">${safeLoc}</span>
                      </div>
                    </div>
                  </div>
                  <div class="flex items-center space-x-1.5 shrink-0 self-end sm:self-center">
                    <a href="${url}" target="_blank" class="px-2.5 py-1.5 rounded-lg bg-zinc-900 hover:bg-zinc-800 text-zinc-300 text-xs border border-zinc-700/60 transition flex items-center space-x-1">
                      <span>↗</span><span>View</span>
                    </a>
                    ${tailorBtn}
                    ${skipBtn}
                  </div>
                </div>
              `;
            }).join('');
            return;
          }

          if (data.stage === 'tailoring') {
            emptyState.classList.add('hidden');
            batchState.classList.add('hidden');
            pendingState.classList.remove('hidden');
            pill.innerText = `● ${data.tailoring_status?.model || 'AI Model'} Active`;
            pill.className = 'text-xs px-2.5 py-0.5 rounded-full bg-cyan-500/20 text-cyan-300 border border-cyan-500/40 font-semibold animate-pulse';
            document.getElementById('job-card-header').className = 'bg-cyan-500/10 border border-cyan-500/20 rounded-xl p-3.5 transition-colors';
            document.getElementById('job-stage-badge').innerText = '🧠 Synthesizing Tailored Application';
            document.getElementById('job-stage-badge').className = 'text-xs font-mono uppercase tracking-wider text-cyan-400 font-semibold';
            document.getElementById('job-title').innerText = data.job?.title || 'Tailoring Application';
            document.getElementById('job-company').innerText = data.job?.company || 'Target Organization';
            document.getElementById('job-pdf-docs').classList.add('hidden');
            document.getElementById('job-btn-approve').disabled = true;
            document.getElementById('job-btn-approve').innerText = data.tailoring_status?.status_text || 'Thinking & Compiling PDFs...';
            document.getElementById('job-btn-skip').disabled = true;
            return;
          }

          // Single Review stage
          if (batchState) batchState.classList.add('hidden');
          emptyState.classList.add('hidden');
          pendingState.classList.remove('hidden');

          pill.innerText = '● Pending Review';
          pill.className = 'text-xs px-2.5 py-0.5 rounded-full bg-amber-500/20 text-amber-400 border border-amber-500/30 font-semibold';
          document.getElementById('job-card-header').className = 'bg-amber-500/10 border border-amber-500/20 rounded-xl p-3.5 transition-colors';
          document.getElementById('job-stage-badge').innerText = '📄 Step 2: Review Generated Application';
          document.getElementById('job-stage-badge').className = 'text-xs font-mono uppercase tracking-wider text-amber-400 font-semibold';
          document.getElementById('job-pdf-docs').classList.remove('hidden');
          document.getElementById('job-btn-approve').innerText = '✅ Approve & Open';
          document.getElementById('job-btn-skip').innerText = '✕ Skip Job';
          document.getElementById('job-tip').innerText = "Tip: You can preview the PDFs above, or use Orion's voice command to approve/skip.";

          if (data.job) {
            const tParam = token ? `&token=${encodeURIComponent(token)}` : '';
            const cvFile = data.job.resume_pdf || data.job.cv_pdf || 'Agrim_Kasaju_Resume.pdf';
            const clFile = data.job.cover_letter_pdf || data.job.cl_pdf || 'Agrim_Kasaju_Cover_Letter.pdf';
            const combFile = data.job.combined_pdf || 'Agrim_Kasaju_Combined.pdf';

            document.getElementById('pdf-resume-link').href = `/api/job/pdf?file=${encodeURIComponent(cvFile)}${tParam}`;
            document.getElementById('pdf-cl-link').href = `/api/job/pdf?file=${encodeURIComponent(clFile)}${tParam}`;
            document.getElementById('pdf-combined-link').href = `/api/job/pdf?file=${encodeURIComponent(combFile)}${tParam}`;
            const saveBtn = document.getElementById('job-btn-save-copy');
            if (saveBtn) {
              saveBtn.innerText = data.job.saved_copy ? '✓ Saved Copy' : 'Save Copy';
            }

            document.getElementById('job-title').innerText = data.job.title || 'Unknown Role';
            document.getElementById('job-company').innerText = data.job.company || 'Unknown Company';
            const link = document.getElementById('job-link');
            link.href = data.job.apply_url || '#';
          }
        } else {
          pill.innerText = '● Idle';
          pill.className = 'text-xs px-2.5 py-0.5 rounded-full bg-emerald-500/10 text-emerald-400';
          emptyState.classList.remove('hidden');
          if (batchState) batchState.classList.add('hidden');
          pendingState.classList.add('hidden');
        }
      } catch (err) {
        console.error("Poll error:", err);
      }
    }

    // Resolve Job (Approve / Skip)
    async function resolveJob(approved) {
      try {
        const res = await fetch('/api/job/resolve', {
          method: 'POST',
          headers: { ...authHeader(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ approved })
        });
        const out = await res.json();
        pollJobBridge();
      } catch (err) {
        alert("Action failed: " + err);
      }
    }

    async function saveJobCopy() {
      try {
        const res = await fetch('/api/job/save_copy', {
          method: 'POST',
          headers: { ...authHeader(), 'Content-Type': 'application/json' },
          body: JSON.stringify({})
        });
        const out = await res.json();
        if (!res.ok) throw new Error(out.error || 'Failed to save copy');
        showToast(out.message || 'Saved copy to output/saved/', '✓');
        pollJobBridge();
      } catch (err) {
        alert("Save copy failed: " + err);
      }
    }


    let currentStockData = null;

    function showToast(msg, icon = '✓') {
      const el = document.getElementById('toast-notify');
      const msgEl = document.getElementById('toast-msg');
      const iconEl = document.getElementById('toast-icon');
      if (!el || !msgEl) return;
      msgEl.innerText = msg;
      if (iconEl) iconEl.innerText = icon;
      el.classList.remove('opacity-0', 'pointer-events-none', 'translate-y-2');
      el.classList.add('opacity-100', 'translate-y-0');
      setTimeout(() => {
        el.classList.remove('opacity-100', 'translate-y-0');
        el.classList.add('opacity-0', 'pointer-events-none', 'translate-y-2');
      }, 2600);
    }

    function scrubSecurityInfo(str) {
      if (!str) return '';
      let s = String(str);
      // 1. Strip full internal URLs (http or https with IP, localhost, or internal ports)
      s = s.replace(/https?:\/\/(?:localhost|\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}|[a-zA-Z0-9.-]+\.ts\.net)(?::\d+)?(?:\/[^\s)]*)?/gi, '');
      // 2. Strip standalone IPv4 addresses with optional port
      s = s.replace(/\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b/g, '');
      // 3. Strip tailscale domain names
      s = s.replace(/\b[a-zA-Z0-9.-]+\.ts\.net(?::\d+)?\b/gi, '');
      // 4. Strip localhost
      s = s.replace(/\blocalhost(?::\d+)?\b/gi, '');
      // 5. Strip tokens / secrets
      s = s.replace(/(?:[?&])?token[=:]\s*[a-zA-Z0-9_\-]+/gi, '');
      s = s.replace(/Bearer\s+[a-zA-Z0-9_\-]+/gi, '');
      // 6. Strip local absolute and file paths
      s = s.replace(/(?:file:\/\/\/[^\s)'"]*|\/home\/[^\s)'"]*|\/tmp\/[^\s)'"]*)/gi, '');
      // 7. Strip common internal ports if leftover
      s = s.replace(/:(?:8000|8088|8080|5000|3000)\b/g, '');
      // 8. Clean up extra whitespace and blank lines
      s = s.replace(/[ \t]{2,}/g, ' ');
      s = s.replace(/\n{3,}/g, '\n\n').trim();
      return s;
    }

    function buildShareText(data) {
      if (!data) return '';
      const symbol = (data.symbol || data.ticker || '').trim().toUpperCase();
      const rawStance = (data.stance || '').toUpperCase();
      let stance = rawStance;
      if (!stance || stance === 'NEUTRAL') {
        const fullText = (data.raw_analysis || data.analysis || '');
        if (fullText.includes('BULLISH')) stance = 'BULLISH';
        else if (fullText.includes('BEARISH')) stance = 'BEARISH';
        else stance = 'NEUTRAL';
      }

      const isBull = stance.includes('BULL') || stance.includes('BUY') || stance.includes('UP');
      const isBear = stance.includes('BEAR') || stance.includes('SELL') || stance.includes('DOWN');
      const stanceEmoji = isBull ? '🟢' : (isBear ? '🔴' : '🟡');

      const priceNum = data.price !== undefined && data.price !== null ? Number(data.price) : (data.current_price !== undefined ? Number(data.current_price) : null);
      const priceStr = priceNum !== null ? `$${priceNum.toFixed(2)}` : 'N/A';
      
      const session = (data.market_session && data.market_session !== 'Regular') ? ` (${data.market_session})` : '';
      const regCloseNum = data.regular_price !== undefined && data.regular_price !== null ? Number(data.regular_price) : null;
      const regCloseStr = (regCloseNum !== null && session) ? ` • Reg Close: $${regCloseNum.toFixed(2)}` : '';
      
      let rangeStr = data.range || '';
      if (!rangeStr && data.two_week_low !== undefined && data.two_week_high !== undefined) {
        rangeStr = `2-Wk: $${Number(data.two_week_low).toFixed(2)} - $${Number(data.two_week_high).toFixed(2)}`;
      }

      let text = `📈 ${symbol} Quantitative Analysis\n`;
      text += `Verdict: ${stanceEmoji} ${stance}\n`;
      text += `Price: ${priceStr}${session}${regCloseStr}\n`;
      if (rangeStr) text += `${rangeStr}\n`;

      const news = (data.news_call || data.news_summary || '').trim();
      if (news && news.toLowerCase() !== 'neutral / none') {
        text += `\n📰 Catalysts & Sentiment:\n${news}\n`;
      }

      const analysis = (data.raw_analysis || data.analysis || '').trim();
      if (analysis) {
        text += `\n📊 Technical Breakdown:\n${analysis}\n`;
      }

      text += `\n🔗 https://finance.yahoo.com/quote/${encodeURIComponent(symbol)}`;
      return scrubSecurityInfo(text);
    }

    async function shareCurrentStock() {
      if (!currentStockData || !currentStockData.symbol) {
        showToast('No active stock analysis to share', '⚠️');
        return;
      }
      const symbol = currentStockData.symbol.trim().toUpperCase();
      const stance = currentStockData.stance || 'Analysis';
      const title = `${symbol} Analysis - ${stance}`;
      const text = buildShareText(currentStockData);
      const publicUrl = `https://finance.yahoo.com/quote/${encodeURIComponent(symbol)}`;

      if (navigator.share) {
        try {
          await navigator.share({
            title: title,
            text: text,
            url: publicUrl
          });
          return;
        } catch (err) {
          if (err.name === 'AbortError') return;
          console.warn('Native share failed, falling back to clipboard:', err);
        }
      }

      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(text);
          showToast(`${symbol} analysis copied (security info stripped)`);
        } else {
          const ta = document.createElement('textarea');
          ta.value = text;
          document.body.appendChild(ta);
          ta.select();
          document.execCommand('copy');
          document.body.removeChild(ta);
          showToast(`${symbol} analysis copied (security info stripped)`);
        }
      } catch (e) {
        alert('Copy failed: ' + e);
      }
    }

    async function shareStockPDF() {
      if (!currentStockData || !currentStockData.symbol) {
        showToast('No active stock analysis to share', '⚠️');
        return;
      }
      const symbol = currentStockData.symbol.trim().toUpperCase();
      const btn = document.getElementById('btn-share-stock');
      const origHTML = btn ? btn.innerHTML : '';
      if (btn) {
        btn.innerHTML = '<span class="inline-block animate-spin mr-1">⌛</span><span>Building PDF...</span>';
        btn.disabled = true;
      }
      showToast(`Building ${symbol} PDF (0% port/IP leak)...`, '📄');

      try {
        const tParam = token ? '&token=' + encodeURIComponent(token) : '';
        const res = await fetch(`/api/stock/pdf?symbol=${encodeURIComponent(symbol)}${tParam}`);
        if (!res.ok) throw new Error('PDF service returned ' + res.status);

        const blob = await res.blob();
        const filename = `${symbol}_Quantitative_Analysis.pdf`;
        const file = new File([blob], filename, { type: 'application/pdf' });

        let sharedNative = false;
        if (navigator.canShare && navigator.canShare({ files: [file] })) {
          try {
            await navigator.share({
              files: [file],
              title: `${symbol} Quantitative Analysis`,
            });
            sharedNative = true;
            showToast(`Shared ${filename} (zero ports/IPs leaked)`);
          } catch (shareErr) {
            if (shareErr.name === 'AbortError') {
              sharedNative = true;
            } else {
              console.warn('Native PDF share failed, downloading instead:', shareErr);
            }
          }
        }

        if (!sharedNative) {
          const blobUrl = URL.createObjectURL(blob);
          const a = document.createElement('a');
          a.href = blobUrl;
          a.download = filename;
          document.body.appendChild(a);
          a.click();
          document.body.removeChild(a);
          setTimeout(() => URL.revokeObjectURL(blobUrl), 3000);
          showToast(`Downloaded ${filename} (zero ports/IPs leaked)`);
        }
      } catch (err) {
        console.error('PDF error:', err);
        showToast('PDF generation failed: ' + err.message, '⚠️');
      } finally {
        if (btn) {
          btn.innerHTML = origHTML;
          btn.disabled = false;
        }
      }
    }

    // Render Stock Card (Data + Graphical Candlestick Chart)
    function renderStockCard(data) {
      if (!data) return;
      currentStockData = data;
      const card = document.getElementById('stock-result-card');
      card.classList.remove('hidden');

      const symbol = data.symbol || '';
      document.getElementById('res-ticker').innerText = symbol;
      const badge = document.getElementById('res-stance-badge');
      const sessionBadge = document.getElementById('res-session-badge');
      const shareBtn = document.getElementById('btn-share-stock');

      if (data.price !== null && data.price !== undefined) {
        if (shareBtn) shareBtn.classList.remove('hidden');
        document.getElementById('res-price').innerText = '$' + Number(data.price).toFixed(2);
        if (data.market_session && data.market_session !== 'Regular') {
          const badgeText = data.market_session === 'Pre-Market' ? 'PRE' : (data.market_session === 'Overnight' ? 'ON' : (data.market_session === 'Closed' ? 'CLOSED' : 'AH'));
          const regText = data.regular_price ? ` (Reg: $${Number(data.regular_price).toFixed(2)})` : '';
          const futText = (data.market_session === 'Overnight' && data.overnight_futures) ? ` • ${data.overnight_futures}` : '';
          if (sessionBadge) {
            sessionBadge.innerText = `${badgeText}${regText}${futText}`;
            sessionBadge.classList.remove('hidden');
          }
        } else {
          if (sessionBadge) sessionBadge.classList.add('hidden');
        }
        const smaText = (data.sma_50 ? ' | 50-SMA: $' + Number(data.sma_50).toFixed(2) : '') + (data.sma_200 ? ' | 200-SMA: $' + Number(data.sma_200).toFixed(2) : '');
        document.getElementById('res-range').innerText = (data.range ? '2-Wk: ' + data.range : '') + smaText;
        const stance = (data.stance || 'NEUTRAL').toUpperCase();
        badge.innerText = stance;
        if (stance.includes('BULL') || stance.includes('BUY') || stance.includes('UP')) {
          badge.className = 'px-2.5 py-1 text-xs font-bold rounded-lg uppercase tracking-wider bg-emerald-500/20 text-emerald-400 border border-emerald-500/30';
        } else if (stance.includes('BEAR') || stance.includes('SELL') || stance.includes('DOWN')) {
          badge.className = 'px-2.5 py-1 text-xs font-bold rounded-lg uppercase tracking-wider bg-rose-500/20 text-rose-400 border border-rose-500/30';
        } else {
          badge.className = 'px-2.5 py-1 text-xs font-bold rounded-lg uppercase tracking-wider bg-amber-500/20 text-amber-400 border border-amber-500/30';
        }
        document.getElementById('res-news-call').innerText = 'Local News Call: ' + (data.news_call || 'Neutral / None');

        // Graphical Candlestick Chart Display
        const chartBox = document.getElementById('chart-container');
        const chartImg = document.getElementById('res-chart');
        if (data.chart_url) {
          const tParam = token ? '&token=' + encodeURIComponent(token) : '';
          chartImg.src = data.chart_url + tParam + '&t=' + (data.timestamp || Date.now());
          chartBox.classList.remove('hidden');
        } else {
          chartBox.classList.add('hidden');
        }
      } else {
        if (sessionBadge) sessionBadge.classList.add('hidden');
        if (shareBtn) shareBtn.classList.add('hidden');
        document.getElementById('res-price').innerText = 'Symbol Not Found';
        document.getElementById('res-range').innerText = 'Check ticker spelling';
        badge.innerText = 'INVALID';
        badge.className = 'px-2.5 py-1 text-xs font-bold rounded-lg uppercase tracking-wider bg-zinc-800 text-zinc-400 border border-zinc-700';
        document.getElementById('res-news-call').innerText = data.raw_analysis || 'No trading data found on Yahoo Finance.';
        document.getElementById('chart-container').classList.add('hidden');
      }

      document.getElementById('res-full-analysis').innerText = data.raw_analysis || data.message || 'No breakdown available.';
      const thinkBox = document.getElementById('think-container');
      const thinkEl = document.getElementById('res-thinking');
      if (thinkBox && thinkEl) {
        if (data.thinking_process) {
          thinkEl.innerText = data.thinking_process;
          thinkBox.classList.remove('hidden');
        } else {
          thinkBox.classList.add('hidden');
        }
      }
    }

    // Execute Stock Analysis
    async function executeStock(customTicker) {
      const ticker = (customTicker || document.getElementById('stock-ticker').value).trim().toUpperCase();
      if (!ticker) return;
      document.getElementById('stock-ticker').value = ticker;

      const loader = document.getElementById('stock-loading');
      const card = document.getElementById('stock-result-card');
      loader.classList.remove('hidden');
      card.classList.add('hidden');

      try {
        const res = await fetch('/api/stock?symbol=' + encodeURIComponent(ticker), { headers: authHeader() });
        const data = await res.json();
        loader.classList.add('hidden');
        renderStockCard(data);

        // Persist to localStorage across page reload
        localStorage.setItem('orion_stock_cache', JSON.stringify({ ...data, timestamp: Date.now() }));
        loadStockHistory();
      } catch (err) {
        loader.classList.add('hidden');
        alert("Stock query failed: " + err);
      }
    }

    // Load Stock History Pills
    async function loadStockHistory() {
      try {
        const res = await fetch('/api/stock/history', { headers: authHeader() });
        const items = await res.json();
        const pillsContainer = document.getElementById('stock-recent-pills');
        if (!items || items.length === 0) {
          pillsContainer.classList.add('hidden');
          return;
        }
        pillsContainer.innerHTML = '<span class="text-zinc-500 text-[11px] self-center mr-1">Recent:</span>';
        items.forEach(item => {
          const btn = document.createElement('button');
          btn.className = 'px-2 py-0.5 rounded bg-zinc-950 border border-zinc-800 hover:border-cyan-500/50 text-zinc-300 font-mono text-[11px] transition';
          btn.innerText = item.symbol;
          btn.onclick = () => {
            document.getElementById('stock-ticker').value = item.symbol;
            renderStockCard(item);
            localStorage.setItem('orion_stock_cache', JSON.stringify({ ...item, timestamp: Date.now() }));
          };
          pillsContainer.appendChild(btn);
        });
        pillsContainer.classList.remove('hidden');

        // Sync currently viewed card with latest data without hijacking the user's input
        if (items.length > 0) {
          const inputEl = document.getElementById('stock-ticker');
          const resTickerEl = document.getElementById('res-ticker');
          const displayedSymbol = (resTickerEl ? resTickerEl.innerText : '').trim().toUpperCase();

          if (displayedSymbol) {
            const match = items.find(it => it.symbol === displayedSymbol);
            if (match) {
              renderStockCard(match);
              localStorage.setItem('orion_stock_cache', JSON.stringify({ ...match, timestamp: Date.now() }));
            }
          } else {
            const isInputActive = document.activeElement === inputEl;
            if (!inputEl.value && !isInputActive) {
              inputEl.value = items[0].symbol;
              renderStockCard(items[0]);
              localStorage.setItem('orion_stock_cache', JSON.stringify({ ...items[0], timestamp: Date.now() }));
            }
          }
        }
      } catch (e) {}
    }

    // Execute Web Search
    async function executeSearch() {
      const q = document.getElementById('search-query').value.trim();
      if (!q) return;

      const out = document.getElementById('search-result');
      out.classList.remove('hidden');
      out.innerText = 'Searching web & summarizing...';

      try {
        const res = await fetch('/api/search?q=' + encodeURIComponent(q), { headers: authHeader() });
        const data = await res.json();
        out.innerText = data.result || 'No summary returned.';
        localStorage.setItem('orion_last_search', JSON.stringify({ q, result: data.result }));
      } catch (err) {
        out.innerText = 'Error performing search: ' + err;
      }
    }

    // Restore cached stock and search on reload
    try {
      const cached = localStorage.getItem('orion_stock_cache');
      if (cached) {
        const d = JSON.parse(cached);
        if (d.symbol) {
          document.getElementById('stock-ticker').value = d.symbol;
          renderStockCard(d);
        }
      }
    } catch (e) {}

    try {
      const cachedS = localStorage.getItem('orion_last_search');
      if (cachedS) {
        const s = JSON.parse(cachedS);
        if (s.q && s.result) {
          document.getElementById('search-query').value = s.q;
          const out = document.getElementById('search-result');
          out.innerText = s.result;
          out.classList.remove('hidden');
        }
      }
    } catch (e) {}

    loadStockHistory();
    setInterval(loadStockHistory, 3500);
    pollPipelineStatus();

    function refreshAll() {
      pollJobBridge();
      pollPipelineStatus();
      loadStockHistory();
    }

    // Keyboard shortcuts for Desktop view
    window.addEventListener('keydown', (e) => {
      if (['INPUT', 'TEXTAREA'].includes(document.activeElement.tagName)) return;
      if (e.key === 'y' || e.key === 'Y') {
        const pending = !document.getElementById('job-pending-state').classList.contains('hidden');
        if (pending) resolveJob(true);
      } else if (e.key === 'n' || e.key === 'N') {
        const pending = !document.getElementById('job-pending-state').classList.contains('hidden');
        if (pending) resolveJob(false);
      }
    });

    // Start background poll every 2.5s
    setInterval(() => {
      pollJobBridge();
      pollPipelineStatus();
    }, 2500);
    pollJobBridge();
    pollPipelineStatus();
  </script>

  <!-- Toast Notification -->
  <div id="toast-notify" class="fixed bottom-6 left-1/2 -translate-x-1/2 z-50 px-4 py-2 bg-zinc-900 border border-zinc-700 text-zinc-100 rounded-xl text-xs font-medium shadow-2xl transition-all duration-300 opacity-0 pointer-events-none translate-y-2 flex items-center space-x-2">
    <span id="toast-icon">✓</span>
    <span id="toast-msg">Notification</span>
  </div>
</body>
</html>
"""


def generate_stock_pdf(symbol: str) -> bytes | None:
    symbol = symbol.strip().upper()
    stock_server = os.getenv("STOCK_SERVER_HOST") or "http://localhost:8000"

    # Fast path: query the Stock Analyzer container's PDF engine directly
    try:
        req_direct = urllib.request.Request(f"{stock_server}/api/stock/report/pdf?ticker={symbol}")
        with urllib.request.urlopen(req_direct, timeout=15) as res_direct:
            if res_direct.status == 200:
                return res_direct.read()
    except Exception:
        pass

    # Secondary path: generate report locally
    data = None
    try:
        req = urllib.request.Request(f"{stock_server}/api/history")
        with urllib.request.urlopen(req, timeout=3) as res:
            hist = json.loads(res.read().decode("utf-8"))
            data = next((item for item in hist if item.get("ticker") == symbol), None)
    except Exception:
        pass

    if not data:
        try:
            req = urllib.request.Request(f"{stock_server}/analyze/{symbol}")
            with urllib.request.urlopen(req, timeout=60) as res:
                data = json.loads(res.read().decode("utf-8"))
        except Exception:
            return None

    if not data or "error" in data:
        return None

    def format_currency(val: float | None) -> str:
        if val is None or val == 0:
            return "N/A"
        abs_val = abs(val)
        sign = "-" if val < 0 else ""
        if abs_val >= 1_000_000_000_000:
            return f"{sign}${abs_val / 1_000_000_000_000:.2f}T"
        if abs_val >= 1_000_000_000:
            return f"{sign}${abs_val / 1_000_000_000:.2f}B"
        if abs_val >= 1_000_000:
            return f"{sign}${abs_val / 1_000_000:.2f}M"
        if abs_val >= 1_000:
            return f"{sign}${abs_val / 1_000:.2f}K"
        return f"{sign}${abs_val:.2f}"

    def clean_pdf_text(text: str, is_unicode: bool = True) -> str:
        if not text:
            return ""
        # Strip emojis and pictographs
        emoji_pattern = re.compile(
            r'[\U00010000-\U0010ffff]|[\u2600-\u27bf]|[\u2300-\u23ff]|[\ufe00-\ufe0f]',
            flags=re.UNICODE
        )
        no_emoji = emoji_pattern.sub('', text)
        no_md = re.sub(r'\*\*(.*?)\*\*', r'\1', no_emoji)
        no_md = re.sub(r'\*(.*?)\*', r'\1', no_md)
        no_md = no_md.replace('—', ' - ').replace('–', ' - ').replace('“', '"').replace('”', '"').replace('‘', "'").replace('’', "'")
        # Sanitize internal network telemetry
        no_ip = re.sub(r'100\.\d{1,3}\.\d{1,3}\.\d{1,3}', 'Internal Node', no_md)
        no_loopback = re.sub(r'127\.0\.0\.1', 'Local Node', no_ip)
        no_ports = re.sub(r':(8000|8080|8088|5173|3000)', '', no_loopback)
        cleaned = no_ports.strip()
        if not is_unicode:
            cleaned = cleaned.replace('•', '-')
            return cleaned.encode('latin-1', 'replace').decode('latin-1')
        return cleaned

    class ModernStockReportPDF(FPDF):
        def __init__(self):
            super().__init__(orientation="P", unit="mm", format="A4")
            self.set_auto_page_break(auto=True, margin=14)
            self.font_family = "Helvetica"
            self.is_unicode = False
            font_reg = "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"
            font_bold = "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
            font_italic = "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf"
            if os.path.exists(font_reg) and os.path.exists(font_bold):
                self.add_font("Sans", "", font_reg)
                self.add_font("Sans", "B", font_bold)
                if os.path.exists(font_italic):
                    self.add_font("Sans", "I", font_italic)
                self.font_family = "Sans"
                self.is_unicode = True

        def header(self):
            self.set_font(self.font_family, "B", 8)
            self.set_text_color(100, 116, 139)
            self.cell(100, 5, "QUANTITATIVE & FUNDAMENTAL RESEARCH REPORT", align="L")
            self.set_font(self.font_family, "", 8)
            bullet_sym = "•" if self.is_unicode else "-"
            self.cell(0, 5, f"INSTITUTIONAL GRADE {bullet_sym} PUBLIC MARKET DATA", align="R")
            self.ln(5.5)
            self.set_draw_color(203, 213, 225)
            self.set_line_width(0.3)
            self.line(14, self.get_y(), 196, self.get_y())
            self.ln(3)

        def footer(self):
            self.set_y(-12)
            self.set_draw_color(226, 232, 240)
            self.set_line_width(0.3)
            self.line(14, self.get_y(), 196, self.get_y())
            self.set_font(self.font_family, "I", 7.5)
            self.set_text_color(148, 163, 184)
            self.cell(0, 8, f"Page {self.page_no()}/{{nb}}   |   Private & Confidential Research Summary   |   Zero Telemetry Exposure", align="C")

        def draw_card(self, x, y, w, h, bg_rgb, border_rgb):
            self.set_fill_color(*bg_rgb)
            self.set_draw_color(*border_rgb)
            self.set_line_width(0.3)
            self.rect(x, y, w, h, style="FD")

    pdf = ModernStockReportPDF()
    pdf.alias_nb_pages()
    pdf.add_page()
    F = pdf.font_family
    is_uni = pdf.is_unicode
    bullet_char = "•" if is_uni else "-"

    # Header Title
    pdf.set_font(F, "B", 18)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(100, 8, f"{symbol} Quantitative Research", new_x="RIGHT", new_y="TOP")

    ts = data.get("timestamp_str") or datetime.now().strftime("%b %d, %Y - %H:%M")
    pdf.set_font(F, "", 8.5)
    pdf.set_text_color(100, 116, 139)
    pdf.cell(0, 8, f"Generated: {ts}", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1)

    # Stance & Color Mapping
    raw_stance = data.get("stance") or (data.get("ensemble") or {}).get("stance", "NEUTRAL")
    clean_stance = clean_pdf_text(raw_stance, is_unicode=is_uni).strip()
    comp_score = data.get("composite_score")
    if comp_score is None and data.get("ensemble"):
        comp_score = data["ensemble"].get("composite_score")
    comp_score = comp_score if comp_score is not None else 50.0

    if "ACCUMULATE" in clean_stance:
        badge_bg = (209, 250, 229)
        badge_border = (52, 211, 153)
        badge_text = (6, 95, 70)
    elif "BULLISH" in clean_stance or "MOMENTUM" in clean_stance:
        badge_bg = (220, 252, 231)
        badge_border = (74, 222, 128)
        badge_text = (22, 101, 52)
    elif "SPECULATIVE" in clean_stance or "REVERSAL" in clean_stance:
        badge_bg = (254, 243, 199)
        badge_border = (251, 191, 36)
        badge_text = (180, 83, 9)
    elif "BEARISH" in clean_stance or "BREAKDOWN" in clean_stance:
        badge_bg = (254, 226, 226)
        badge_border = (248, 113, 113)
        badge_text = (153, 27, 27)
    else:
        badge_bg = (241, 245, 249)
        badge_border = (203, 213, 225)
        badge_text = (71, 85, 105)

    # Executive Header Card (182mm wide, 18mm high)
    start_y = pdf.get_y()
    pdf.draw_card(14, start_y, 182, 18, (248, 250, 252), (226, 232, 240))

    # Left Pill: Stance
    pdf.set_xy(17, start_y + 3)
    pdf.set_fill_color(*badge_bg)
    pdf.set_draw_color(*badge_border)
    pdf.set_text_color(*badge_text)
    pdf.set_font(F, "B", 9.5)
    pdf.cell(78, 6.5, f"STANCE: {clean_stance}", fill=True, border=1, align="C")

    # Left Pill: Composite Score
    pdf.set_xy(17, start_y + 10.5)
    pdf.set_font(F, "B", 8.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(78, 4.5, f"Institutional Composite Score: {comp_score:.1f} / 100", align="C")

    # Right Block: Price & Technical Summary
    price = data.get("current_price") or data.get("price") or 0.0
    session = data.get("market_session", "Regular")
    reg_price = data.get("regular_price")
    low = data.get("two_week_low", 0.0)
    high = data.get("two_week_high", 0.0)
    sma_50 = data.get("sma_50")
    sma_200 = data.get("sma_200")
    bb_low = data.get("bb_lower")

    pdf.set_xy(100, start_y + 2.5)
    pdf.set_font(F, "B", 12)
    pdf.set_text_color(15, 23, 42)
    session_tag = f" ({session})" if session != "Regular" else ""
    pdf.cell(93, 5.5, f"${price:.2f}{session_tag}", align="L")

    pdf.set_xy(100, start_y + 8)
    pdf.set_font(F, "", 8)
    pdf.set_text_color(71, 85, 105)
    close_info = f"Reg Close: ${reg_price:.2f}  |  " if (reg_price and session != "Regular") else ""
    pdf.cell(93, 4, f"{close_info}2-Wk Range: ${low:.2f} - ${high:.2f}", align="L")

    pdf.set_xy(100, start_y + 12.5)
    sma_strs = []
    if sma_50: sma_strs.append(f"50-SMA: ${sma_50:.2f}")
    if sma_200: sma_strs.append(f"200-SMA: ${sma_200:.2f}")
    if bb_low: sma_strs.append(f"Lower-BB: ${bb_low:.2f}")
    pdf.cell(93, 4, "  |  ".join(sma_strs), align="L")

    pdf.set_y(start_y + 20)

    # Technical Volatility & Dynamic Factor Weights Strip
    tech_box_y = pdf.get_y()
    pdf.draw_card(14, tech_box_y, 182, 11, (255, 255, 255), (226, 232, 240))
    pdf.set_xy(16, tech_box_y + 1.5)
    pdf.set_font(F, "", 7.8)
    pdf.set_text_color(71, 85, 105)

    rsi_14 = data.get("rsi_14", 50.0)
    dd_pct = data.get("drawdown_2w_pct", 0.0)
    exh_label = data.get("exhaustion_label") or "NORMAL"
    ens = data.get("ensemble") or {}
    regime = ens.get("regime_mode") or "STANDARD"
    f_sc = ens.get("fundamental_score", 0)
    c_sc = ens.get("catalyst_score", 0)
    t_sc = ens.get("technical_score", 0)

    line1 = f"Technical Volatility: RSI(14): {rsi_14:.1f}   {bullet_char}   Drawdown: {dd_pct:+.1f}% from peak   {bullet_char}   State: {exh_label}   {bullet_char}   Regime: {regime}"
    line2 = f"Multi-Factor Dynamic Weights: Fundamental Health: {f_sc:.0f}/100   {bullet_char}   Catalyst Conviction: {c_sc:.0f}/100   {bullet_char}   Microstructure Support: {t_sc:.0f}/100"
    pdf.cell(178, 3.8, clean_pdf_text(line1, is_unicode=is_uni), align="L")
    pdf.set_xy(16, tech_box_y + 5.5)
    pdf.cell(178, 3.8, clean_pdf_text(line2, is_unicode=is_uni), align="L")

    pdf.set_y(tech_box_y + 13)

    # Fundamental Health & Net Loss Inflection Forecast Card
    fund = data.get("fundamentals") or {}
    qwen = data.get("qwen_synthesis") or {}
    fund_y = pdf.get_y()

    bullets = ens.get("derivation_bullets") or []
    fund_card_h = 24 + (len(bullets) * 4.5)
    pdf.draw_card(14, fund_y, 182, fund_card_h, (248, 250, 252), (203, 213, 225))

    pdf.set_xy(17, fund_y + 2.5)
    pdf.set_font(F, "B", 8.5)
    pdf.set_text_color(15, 23, 42)
    if fund.get("is_etf"):
        pdf.cell(176, 4.5, "FUND ASSET & PRODUCT STRUCTURE (EXCHANGE-TRADED FUND / ETF)", align="L")
        cat = fund.get("category") or "Exchange Traded Fund"
        fam = fund.get("fund_family") or "Fund Sponsor"
        aum_str = format_currency(fund.get("total_assets")) if fund.get("total_assets") else "N/A"
        nav_str = f"${fund.get('nav_price'):.2f}" if fund.get("nav_price") else "N/A"
        beta_str = f"{fund.get('beta'):.2f}x" if fund.get("beta") else "N/A"
        yield_str = f"{fund.get('yield_pct'):.2f}%" if fund.get("yield_pct") else "N/A"

        pdf.set_xy(17, fund_y + 7.5)
        pdf.set_font(F, "", 8)
        pdf.set_text_color(51, 65, 85)
        pdf.cell(176, 4, clean_pdf_text(f"{bullet_char} Product Structure: {cat}   |   Issuer: {fam}", is_unicode=is_uni), align="L")

        pdf.set_xy(17, fund_y + 12)
        pdf.cell(176, 4, clean_pdf_text(f"{bullet_char} Assets Under Management: {aum_str}   |   NAV: {nav_str}   |   Leverage Beta: {beta_str}   |   Yield: {yield_str}", is_unicode=is_uni), align="L")
    else:
        pdf.cell(176, 4.5, "EARNINGS QUALITY & NET LOSS INFLECTION FORECAST", align="L")

        yoy = f"{fund.get('revenue_yoy_growth_pct', 0):+.1f}%" if fund.get("revenue_yoy_growth_pct") is not None else "N/A"
        gm = f"{fund.get('gross_margin_pct', 0):.1f}%" if fund.get("gross_margin_pct") is not None else "N/A"
        q_regime = qwen.get("earnings_quality_regime") or ("CAPEX_HYPER_SCALING" if fund.get("capex_expansion_flag") else "PROFITABLE_GROWTH")
        loss_traj = qwen.get("predicted_next_q_loss_trajectory") or "STABLE"
        dip_legit = qwen.get("dip_buying_legitimacy") or "SPECULATIVE_BOUNCE"

        pdf.set_xy(17, fund_y + 7.5)
        pdf.set_font(F, "", 8)
        pdf.set_text_color(51, 65, 85)
        pdf.cell(176, 4, clean_pdf_text(f"{bullet_char} YoY Revenue Velocity: {yoy}   |   Gross Margin: {gm}   |   Earnings Quality: {q_regime}", is_unicode=is_uni), align="L")

        pdf.set_xy(17, fund_y + 12)
        pdf.cell(176, 4, clean_pdf_text(f"{bullet_char} Next-Quarter Loss Trajectory: {loss_traj}   |   Dip-Buying Legitimacy: {dip_legit}", is_unicode=is_uni), align="L")

    curr_b_y = fund_y + 17
    pdf.set_font(F, "", 7.8)
    pdf.set_text_color(71, 85, 105)
    for bullet in bullets:
        pdf.set_xy(17, curr_b_y)
        pdf.multi_cell(176, 4, clean_pdf_text(f"{bullet_char} {bullet}", is_unicode=is_uni))
        curr_b_y = pdf.get_y()

    pdf.set_y(fund_y + fund_card_h + 3)

    # 14-Day Candlestick Chart Inset
    chart_file = None
    for candidate in [
        f"/tmp/{symbol}_chart.png",
        f"~/Downloads/stock-analyzer/output/{symbol}_chart.png",
        f"~/Downloads/stock-analyzer/output/{symbol}_chart_compressed.png",
    ]:
        if os.path.exists(candidate):
            chart_file = candidate
            break

    if not chart_file:
        try:
            req_img = urllib.request.Request(f"{stock_server}/charts/{symbol}_chart.png")
            with urllib.request.urlopen(req_img, timeout=4) as res_img:
                tmp_chart = f"/tmp/{symbol}_pdf_chart.png"
                with open(tmp_chart, "wb") as f_img:
                    f_img.write(res_img.read())
                chart_file = tmp_chart
        except Exception:
            chart_file = None

    if chart_file and os.path.exists(chart_file):
        pdf.set_font(F, "B", 8.5)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(0, 4.5, "14-Day Candlestick & Volume Profile (Amber: 50-SMA  |  Purple: 200-SMA  |  Cyan Dotted: Lower-BB)", new_x="LMARGIN", new_y="NEXT")
        img_y = pdf.get_y() + 1
        chart_w = 182
        chart_h = 110
        try:
            import struct
            with open(chart_file, "rb") as f_dim:
                dim_data = f_dim.read(24)
                if len(dim_data) >= 24 and dim_data[:8] == b"\x89PNG\r\n\x1a\n":
                    pw, ph = struct.unpack(">II", dim_data[16:24])
                    if pw > 0 and ph > 0:
                        ar = pw / ph
                        chart_h = min(114, chart_w / ar)
        except Exception:
            chart_h = 110
        pdf.image(chart_file, x=14, y=img_y, w=chart_w, h=chart_h)
        pdf.set_draw_color(226, 232, 240)
        pdf.set_line_width(0.3)
        pdf.rect(14, img_y, chart_w, chart_h)

    # ==================== PAGE 2 ====================
    pdf.add_page()

    # Forensic Catalysts & News Headwinds
    news_summary = data.get("news_summary", "").strip()
    if news_summary:
        pdf.set_font(F, "B", 10.5)
        pdf.set_text_color(15, 23, 42)
        news_source = data.get("news_source", "Forensic Synthesis")
        pdf.cell(0, 5, f"Forensic Catalysts & News Digest ({clean_pdf_text(news_source, is_unicode=is_uni)})", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1.5)

        lines = news_summary.split("\n")
        pdf.set_font(F, "", 8.2)
        pdf.set_text_color(51, 65, 85)
        for line in lines:
            l = line.strip()
            if not l:
                pdf.ln(1)
                continue
            if l.startswith(("1.", "2.", "3.")):
                pdf.ln(1.5)
                pdf.set_font(F, "B", 8.5)
                pdf.set_text_color(15, 23, 42)
                pdf.cell(0, 4.5, clean_pdf_text(l, is_unicode=is_uni), new_x="LMARGIN", new_y="NEXT")
                pdf.set_font(F, "", 8.2)
                pdf.set_text_color(51, 65, 85)
            elif l.startswith("Forensic Thesis:"):
                pdf.ln(1.5)
                th_y = pdf.get_y()
                pdf.draw_card(14, th_y, 182, 13, (241, 245, 249), (203, 213, 225))
                pdf.set_xy(16, th_y + 1.5)
                pdf.set_font(F, "I", 8)
                pdf.multi_cell(178, 4, clean_pdf_text(l, is_unicode=is_uni))
                pdf.set_y(th_y + 15)
            else:
                clean_l = l.lstrip("-*• ")
                if any(k in clean_l for k in ["[INSIDER BUY]", "[FDA", "[OFFERING", "[CONTRACT", "[M&A", "[EARNINGS BEAT", "[PRIORITY", "⚡"]):
                    pdf.set_x(18)
                    pdf.set_font(F, "B", 8.2)
                    pdf.set_text_color(180, 83, 9)  # warm amber/bronze for institutional catalyst
                    pdf.multi_cell(176, 4.2, clean_pdf_text(f"{bullet_char} {clean_l}", is_unicode=is_uni))
                    pdf.set_font(F, "", 8.2)
                    pdf.set_text_color(51, 65, 85)
                elif l.startswith(("- ", "* ", "• ")):
                    pdf.set_x(18)
                    pdf.multi_cell(176, 4.2, clean_pdf_text(f"{bullet_char} {clean_l}", is_unicode=is_uni))
                else:
                    pdf.set_x(14)
                    pdf.multi_cell(182, 4.2, clean_pdf_text(clean_l, is_unicode=is_uni))

    pdf.ln(3)

    # Quantitative Microstructure & Execution Plans
    analysis_text = data.get("analysis", "")
    if analysis_text:
        pdf.set_font(F, "B", 10.5)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(0, 5.5, "Quantitative Microstructure & Execution Plans", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1.5)

        clean_analysis = clean_pdf_text(analysis_text, is_unicode=is_uni)
        paragraphs = clean_analysis.split("\n")
        pdf.set_font(F, "", 8.2)
        pdf.set_text_color(51, 65, 85)

        verdict_lines = []
        in_verdict = False

        for line in paragraphs:
            l = line.strip()
            if not l:
                continue

            if "FINAL OPERATIONAL VERDICT:" in l:
                in_verdict = True
                verdict_lines.append(l)
                continue
            if in_verdict:
                verdict_lines.append(l)
                continue

            if any(h in l for h in ["1. Technical Structure", "2. Microstructure Dual", "3. Two-Way Symmetric", "4. Operational Stance"]):
                pdf.ln(1.5)
                pdf.set_font(F, "B", 8.5)
                pdf.set_text_color(15, 23, 42)
                pdf.cell(0, 4.5, l, new_x="LMARGIN", new_y="NEXT")
                pdf.set_font(F, "", 8.2)
                pdf.set_text_color(51, 65, 85)
            elif "Bullish Breakout Plan:" in l:
                pdf.ln(1)
                pdf.set_font(F, "B", 8.5)
                pdf.set_text_color(22, 101, 52)
                marker = "▲ " if is_uni else "[+] "
                pdf.cell(0, 4.2, f"{marker}{l.replace('*', '').strip()}", new_x="LMARGIN", new_y="NEXT")
                pdf.set_font(F, "", 8.2)
                pdf.set_text_color(51, 65, 85)
            elif "Bearish Breakdown Plan:" in l:
                pdf.ln(1)
                pdf.set_font(F, "B", 8.5)
                pdf.set_text_color(153, 27, 27)
                marker = "▼ " if is_uni else "[-] "
                pdf.cell(0, 4.2, f"{marker}{l.replace('*', '').strip()}", new_x="LMARGIN", new_y="NEXT")
                pdf.set_font(F, "", 8.2)
                pdf.set_text_color(51, 65, 85)
            else:
                clean_l = l.lstrip("-*• ")
                if l.startswith(("- ", "* ", "• ")):
                    pdf.set_x(18)
                    pdf.multi_cell(176, 4, f"{bullet_char} {clean_l}")
                else:
                    pdf.set_x(14)
                    pdf.multi_cell(182, 4, clean_l)

        # Render Executive Verdict Box at bottom of Page 2
        if verdict_lines:
            pdf.ln(3)
            v_y = pdf.get_y()
            pdf.draw_card(14, v_y, 182, 20, (248, 250, 252), badge_border)
            pdf.set_xy(17, v_y + 2.5)
            pdf.set_font(F, "B", 9)
            pdf.set_text_color(*badge_text)
            pdf.cell(176, 4.5, verdict_lines[0], align="L")
            if len(verdict_lines) > 1:
                pdf.set_xy(17, v_y + 8)
                pdf.set_font(F, "", 8)
                pdf.set_text_color(51, 65, 85)
                pdf.multi_cell(176, 4, " ".join(verdict_lines[1:]))

    return bytes(pdf.output())


def launch_job_pipeline(
    mode: str = "scrape",
    url: str = "",
    company: str = "",
    title: str = "",
    seasons: str = "all",
    locations: str = "all",
    roles: str = "all",
    location: str = "",
    description: str = "",
) -> tuple[bool, int | None, str]:
    """Helper to start the headless job search pipeline in background with proper environment."""
    python_bin = "~/Downloads/ai_job_search/.venv/bin/python"
    script_path = "~/Downloads/ai_job_search/ai_job_search/framework/headless.py"

    cmd = [python_bin, script_path, "--mode", mode]
    if mode == "manual" and url:
        cmd.extend(["--url", url])
        if company:
            cmd.extend(["--company", company])
        if title:
            cmd.extend(["--title", title])
        if location:
            cmd.extend(["--location", location])
        if description:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="orion_manual_desc_",
                suffix=".txt",
                delete=False,
            ) as tmp_desc:
                tmp_desc.write(description)
                cmd.extend(["--description-file", tmp_desc.name])
    elif mode == "scrape":
        if seasons and seasons != "all":
            cmd.extend(["--seasons", seasons])
        if locations and locations != "all":
            cmd.extend(["--locations", locations])
        if roles and roles != "all":
            cmd.extend(["--roles", roles])

    env = os.environ.copy()
    job_env_file = Path("~/Downloads/ai_job_search/.env")
    job_keys_file = Path("~/Downloads/ai_job_search/ai_job_search/config/api_keys.json")
    if job_env_file.exists():
        try:
            for line in job_env_file.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip("'\"")
        except Exception:
            pass
    if job_keys_file.exists():
        try:
            k_data = json.loads(job_keys_file.read_text(encoding="utf-8"))
            if "gemini_api_key" in k_data:
                env["GEMINI_API_KEY"] = k_data["gemini_api_key"]
                env["GOOGLE_API_KEY"] = k_data["gemini_api_key"]
            if "groq_api_key" in k_data:
                env["GROQ_API_KEY"] = k_data["groq_api_key"]
        except Exception:
            pass

    try:
        log_file = open("~/Downloads/ai_job_search/ai_job_search/headless.log", "a")
        proc = subprocess.Popen(
            cmd,
            cwd="~/Downloads/ai_job_search/ai_job_search",
            env=env,
            stdout=log_file,
            stderr=log_file,
            start_new_session=True
        )
        status_file = Path.home() / ".orion_job_status.json"
        active_model_label = _format_model_label(
            env.get("CV_MODEL") or _read_configured_cv_model_label(),
            env.get("GEMINI_THINKING_LEVEL", ""),
        )
        status_file.write_text(json.dumps({
            "running": True,
            "status_text": "Starting background pipeline...",
            "current_job": f"{company or 'Auto'} {title or ''}".strip(),
            "progress": "Starting",
            "model": active_model_label,
            "pid": proc.pid,
            "timestamp": time.time()
        }))
        return True, proc.pid, "Pipeline started in background."
    except Exception as e:
        return False, None, str(e)


def _format_model_label(model_name: str, thinking_level: str = "") -> str:
    raw = (model_name or "").strip()
    if not raw:
        return "AI Model"
    if " " in raw and "-" not in raw:
        return raw
    level = (thinking_level or "").strip().lower()
    base = raw
    for suffix in ("-high", "-medium", "-low"):
        if base.lower().endswith(suffix):
            base = base[: -len(suffix)]
            if not level:
                level = suffix[1:]
            break
    parts = [part.capitalize() if part.isalpha() else part for part in base.replace("_", "-").split("-") if part]
    label = " ".join(parts) if parts else raw
    if level in ("low", "medium", "high") and level not in label.lower():
        label = f"{label} {level.capitalize()}"
    return label


def _read_configured_cv_model_label() -> str:
    cv_model = os.environ.get("CV_MODEL", "")
    thinking = os.environ.get("GEMINI_THINKING_LEVEL", "")
    for env_path in (
        Path("~/Downloads/ai_job_search/.env"),
        Path("~/Downloads/ai_job_search/ai_job_search/.env"),
    ):
        if env_path.exists():
            try:
                for line in env_path.read_text(encoding="utf-8").splitlines():
                    if "=" in line and not line.lstrip().startswith("#"):
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if k == "CV_MODEL" and v:
                            cv_model = v
                        elif k == "GEMINI_THINKING_LEVEL" and v:
                            thinking = v
            except Exception:
                pass
    return _format_model_label(cv_model or "gemini-4-hydrogen-medium", thinking)


class DashboardRequestHandler(BaseHTTPRequestHandler):

    def _check_auth(self) -> bool:
        """Validates token strictly from Authorization header or URL query parameters."""
        # 1. Check Authorization: Bearer <token>
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            client_token = auth.split("Bearer ", 1)[1].strip()
            if secrets.compare_digest(client_token, AUTH_TOKEN):
                return True

        # 2. Check query parameter ?token=<token>
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if "token" in qs and secrets.compare_digest(qs["token"][0], AUTH_TOKEN):
            return True

        return False

    def _send_cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        else:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS, HEAD")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")

    def _send_json(self, data: dict, status: int = 200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(200)
        self._send_cors_headers()
        self.end_headers()

    def _render_html(self) -> bytes:
        tailscale_display = f"{TAILSCALE_IP}:{PORT}" if TAILSCALE_IP else "Not configured"
        remote_llm_display = f"{REMOTE_LLM_HOST} (Linked)" if REMOTE_LLM_HOST else "Disabled"
        dist_index = BASE_DIR / "frontend" / "dist" / "index.html"
        if dist_index.exists():
            template = dist_index.read_text(encoding="utf-8")
        else:
            template = HTML_TEMPLATE
        rendered_html = (
            template
            .replace("__TAILSCALE_ADDR__", tailscale_display)
            .replace("__REMOTE_LLM_HOST__", remote_llm_display)
        )
        return rendered_html.encode("utf-8")

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ["/", "/index.html"]:
            html_bytes = self._render_html()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
        else:
            self.send_response(200)
            self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # Serve Dashboard Root HTML (zero token leakage)
        if path in ["/", "/index.html"]:
            html_bytes = self._render_html()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
            self.wfile.write(html_bytes)
            return

        # Serve Root PWA / Icon Assets
        if path in ["/manifest.webmanifest", "/apple-touch-icon.png", "/favicon.svg"] or (path.startswith("/pwa-") and path.endswith(".png")):
            dist_dir = (BASE_DIR / "frontend" / "dist").resolve()
            clean_name = Path(path.lstrip("/")).name
            target_asset = (dist_dir / clean_name).resolve()
            if target_asset.is_relative_to(dist_dir) and target_asset.is_file():
                ext = target_asset.suffix.lower()
                content_type = {
                    ".webmanifest": "application/manifest+json",
                    ".svg": "image/svg+xml",
                    ".png": "image/png",
                }.get(ext, "application/octet-stream")
                try:
                    data = target_asset.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-cache, must-revalidate")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                except Exception:
                    pass
            self.send_response(404)
            self.end_headers()
            return

        # Serve Vite Static Assets (/assets/*)
        if path.startswith("/assets/"):
            asset_dir = (BASE_DIR / "frontend" / "dist" / "assets").resolve()
            clean_name = Path(path[len("/assets/"):]).name
            target_asset = (asset_dir / clean_name).resolve()
            if target_asset.is_relative_to(asset_dir) and target_asset.is_file():
                ext = target_asset.suffix.lower()
                content_type = {
                    ".js": "application/javascript",
                    ".css": "text/css",
                    ".svg": "image/svg+xml",
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".woff": "font/woff",
                    ".woff2": "font/woff2",
                }.get(ext, "application/octet-stream")
                try:
                    data = target_asset.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                except Exception:
                    pass
            self.send_response(404)
            self.end_headers()
            return

        # Stock Chart Image Proxy (Allowed without auth header for standard <img> tags)
        if path == "/api/stock/chart":
            ticker = qs.get("ticker", [""])[0].strip().upper()
            if not ticker or not re.match(r"^[A-Z0-9.-]{1,10}$", ticker):
                self._send_json({"error": "Invalid ticker"}, status=400)
                return
            try:
                stock_server = os.getenv("STOCK_SERVER_HOST") or "http://localhost:8000"
                chart_url = f"{stock_server}/charts/{ticker}_chart.png"
                req = urllib.request.Request(chart_url)
                with urllib.request.urlopen(req, timeout=5) as res:
                    img_bytes = res.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(img_bytes)))
                    self.send_header("Cache-Control", "public, max-age=60")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(img_bytes)
                    return
            except Exception as e:
                self._send_json({"error": f"Chart not found: {e}"}, status=404)
                return

        # Security check for all API endpoints
        if not self._check_auth():
            self._send_json({"error": "Unauthorized. Invalid or missing token."}, status=401)
            return

        # API: Check Pending Job Bridge
        if path == "/api/job/pending":
            state = bridge.get_current_state()

            # Read pipeline status to dynamically track AI tailoring progress
            status_file = Path.home() / ".orion_job_status.json"
            tailoring_status = None
            if status_file.exists():
                try:
                    s_data = json.loads(status_file.read_text(encoding="utf-8"))
                    if s_data.get("running"):
                        tailoring_status = {
                            "running": True,
                            "status_text": s_data.get("status_text", ""),
                            "current_job": s_data.get("current_job", ""),
                            "progress": s_data.get("progress", ""),
                            "model": s_data.get("model") or _read_configured_cv_model_label(),
                        }
                except Exception:
                    pass

            if state and state.get("stage") == "need_location" and state.get("status") == "pending":
                self._send_json({
                    "pending": True,
                    "stage": "need_location",
                    "status": "pending",
                    "needs_description": bool(state.get("needs_description", False)),
                    "tailoring_status": tailoring_status,
                    "job": state.get("job") or {},
                })
                return

            # If pipeline is running and actively tailoring a job:
            if tailoring_status and tailoring_status.get("running"):
                st = tailoring_status.get("status_text", "").lower()
                if any(w in st for w in ["tailor", "scrap", "export", "waiting"]):
                    # If state is screen_batch, maintain the batch with active candidate highlighted
                    if state and state.get("stage") == "screen_batch":
                        candidates = state.get("candidates") or []
                        self._send_json({
                            "pending": True,
                            "stage": "screen_batch",
                            "status": "selected",
                            "selected_key": state.get("selected_key"),
                            "tailoring_status": tailoring_status,
                            "candidates": candidates,
                            "count": len(candidates),
                        })
                        return
                    # Otherwise, if in single/manual tailoring mode:
                    elif not state or state.get("status") not in ("pending", "selected"):
                        comp_title = tailoring_status.get("current_job", "")
                        comp = comp_title.split(" - ")[0] if " - " in comp_title else comp_title
                        title = comp_title.split(" - ")[1] if " - " in comp_title else "Position"
                        self._send_json({
                            "pending": True,
                            "stage": "tailoring",
                            "status": "processing",
                            "selected_key": state.get("selected_key") if state else None,
                            "tailoring_status": tailoring_status,
                            "job": {
                                "company": comp,
                                "title": title,
                                "stage": "tailoring"
                            }
                        })
                        return

            if not state or state.get("status") not in ("pending", "selected"):
                self._send_json({"pending": False})
                return

            stage = state.get("stage", "review")
            if stage == "screen_batch":
                candidates = state.get("candidates") or []
                self._send_json({
                    "pending": True,
                    "stage": "screen_batch",
                    "status": state.get("status"),
                    "selected_key": state.get("selected_key"),
                    "tailoring_status": tailoring_status,
                    "candidates": candidates,
                    "count": len(candidates),
                })
                return

            if stage == "review":
                pending = state.get("job") or {}
                if "cv_pdf" in pending and "resume_pdf" not in pending:
                    pending["resume_pdf"] = pending["cv_pdf"]
                if "cl_pdf" in pending and "cover_letter_pdf" not in pending:
                    pending["cover_letter_pdf"] = pending["cl_pdf"]
                if "resume_pdf" in pending and "cv_pdf" not in pending:
                    pending["cv_pdf"] = pending["resume_pdf"]
                if "cover_letter_pdf" in pending and "cl_pdf" not in pending:
                    pending["cl_pdf"] = pending["cover_letter_pdf"]
                self._send_json({
                    "pending": True,
                    "stage": "review",
                    "status": state.get("status"),
                    "selected_key": state.get("selected_key"),
                    "tailoring_status": tailoring_status,
                    "job": pending,
                })
                return

            self._send_json({"pending": False})
            return

        # API: Query Headless Job Search Pipeline Status
        if path == "/api/job/status":
            status_file = Path.home() / ".orion_job_status.json"
            if status_file.exists():
                try:
                    data = json.loads(status_file.read_text(encoding="utf-8"))
                    pid = data.get("pid")
                    if pid and data.get("running"):
                        try:
                            with open(f"/proc/{pid}/status", "r") as pf:
                                if "State:\tZ" in pf.read():
                                    data["running"] = False
                                    data["status_text"] = "Pipeline completed."
                        except OSError:
                            data["running"] = False
                            data["status_text"] = "Pipeline completed."
                    self._send_json(data)
                    return
                except Exception:
                    pass
            self._send_json({"running": False, "status_text": "Idle"})
            return

        # API: Query Job History (Applied and Skipped)
        if path == "/api/job/history":
            history = get_job_history()
            self._send_json(history)
            return

        # API: Query Simplify Persistent Session Status
        if path == "/api/simplify/status":
            self._send_json(get_simplify_status())
            return

        # API: Get Raw applied_jobs.json payload for copy-pasting
        if path == "/api/job/applied_raw":
            from job_history import APPLIED_FILE, _load_json
            applied_keys = _load_json(APPLIED_FILE, [])
            clean_keys = [k if isinstance(k, str) else k.get("job_key") for k in applied_keys if k]
            self._send_json({"applied_keys": clean_keys, "count": len(clean_keys)})
            return

        # API: Serve / Download Generated Job Application PDFs
        if path == "/api/job/pdf":
            req_file = qs.get("file", [""])[0].strip()
            if not req_file:
                self._send_json({"error": "Missing file parameter"}, status=400)
                return

            raw_path = Path(req_file)
            if ".." in raw_path.parts or raw_path.is_absolute():
                self._send_json({"error": "Invalid file path"}, status=400)
                return

            rel_parts = (
                list(raw_path.parts[1:])
                if raw_path.parts and raw_path.parts[0].lower() == "output"
                else list(raw_path.parts)
            )
            if not rel_parts:
                self._send_json({"error": "Missing file parameter"}, status=400)
                return

            if not rel_parts[-1].lower().endswith(".pdf"):
                rel_parts[-1] += ".pdf"

            pdf_dir = Path(job_approval.AI_JOB_SEARCH_OUTPUT_DIR).resolve()
            if not pdf_dir.is_dir():
                self._send_json({"error": "PDF output directory not found"}, status=404)
                return

            rel_sub = Path(*rel_parts)
            clean_name = rel_parts[-1]
            search_dir = (pdf_dir / rel_sub.parent).resolve()
            target_pdf = (pdf_dir / rel_sub).resolve()

            # Intelligent resolution for space vs underscore variants within the target directory
            if not (target_pdf.is_relative_to(pdf_dir) and target_pdf.is_file()):
                if search_dir.is_relative_to(pdf_dir) and search_dir.is_dir():
                    for alt in [
                        clean_name.replace(" ", "_"),
                        clean_name.replace("_", " "),
                        "".join(x for x in clean_name if x.isalnum() or x in "._-").replace(" ", "_"),
                    ]:
                        cand = (search_dir / alt).resolve()
                        if cand.is_relative_to(pdf_dir) and cand.is_file():
                            target_pdf = cand
                            clean_name = alt
                            break

            if not (target_pdf.is_relative_to(pdf_dir) and target_pdf.is_file()):
                if search_dir.is_relative_to(pdf_dir) and search_dir.is_dir():
                    cand_norm = clean_name.lower().replace(" ", "_")
                    for p in search_dir.iterdir():
                        if p.is_file() and p.name.lower().replace(" ", "_") == cand_norm:
                            cand_res = p.resolve()
                            if cand_res.is_relative_to(pdf_dir):
                                target_pdf = cand_res
                                clean_name = p.name
                                break

            def _resolve_pending_rel(job_file: str | None) -> Path | None:
                if not job_file:
                    return None
                jp = Path(str(job_file).strip())
                if ".." in jp.parts or jp.is_absolute():
                    return None
                jparts = jp.parts[1:] if jp.parts and jp.parts[0].lower() == "output" else jp.parts
                if not jparts:
                    return None
                cand = (pdf_dir / Path(*jparts)).resolve()
                return cand if cand.is_file() and cand.is_relative_to(pdf_dir) else None

            # Intelligent resolution for generic names (e.g. resume.pdf, cover_letter.pdf, combined.pdf)
            if not (target_pdf.is_relative_to(pdf_dir) and target_pdf.is_file()):
                generic_lower = clean_name.lower()
                pending = bridge.get_pending_job() or {}

                resolved_path = None
                if generic_lower in ("resume.pdf", "cv.pdf"):
                    resolved_path = _resolve_pending_rel(pending.get("resume_pdf") or pending.get("cv_pdf"))
                    if not resolved_path:
                        resumes = sorted(
                            pdf_dir.glob("*[Rr]esume*.pdf"),
                            key=lambda p: p.stat().st_mtime,
                            reverse=True,
                        )
                        if resumes:
                            resolved_path = resumes[0]

                elif generic_lower in ("cover_letter.pdf", "coverletter.pdf", "cl.pdf"):
                    resolved_path = _resolve_pending_rel(pending.get("cover_letter_pdf") or pending.get("cl_pdf"))
                    if not resolved_path:
                        letters = sorted(
                            pdf_dir.glob("*[Cc]over*[Ll]etter*.pdf"),
                            key=lambda p: p.stat().st_mtime,
                            reverse=True,
                        )
                        if letters:
                            resolved_path = letters[0]

                elif generic_lower in ("combined.pdf", "combined_application.pdf"):
                    resolved_path = _resolve_pending_rel(pending.get("combined_pdf"))
                    if not resolved_path:
                        combineds = sorted(
                            pdf_dir.glob("*[Cc]ombined*.pdf"),
                            key=lambda p: p.stat().st_mtime,
                            reverse=True,
                        )
                        if combineds:
                            resolved_path = combineds[0]

                if resolved_path and resolved_path.is_file() and resolved_path.is_relative_to(pdf_dir):
                    target_pdf = resolved_path
                    clean_name = target_pdf.name

            if not target_pdf.is_relative_to(pdf_dir) or not target_pdf.is_file():
                self._send_json({"error": f"PDF not found: {clean_name}"}, status=404)
                return

            try:
                pdf_bytes = target_pdf.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.send_header("Content-Disposition", f'inline; filename="{clean_name}"')
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(pdf_bytes)
                return
            except Exception as e:
                self._send_json({"error": f"Error reading PDF: {e}"}, status=500)
                return

        # API: Generate and Serve Stock Analysis PDF Report
        if path in ("/api/stock/pdf", "/api/stock/report/pdf"):
            symbol = (qs.get("symbol", [""])[0] or qs.get("ticker", [""])[0]).strip().upper()
            if not symbol or not re.match(r"^[A-Z0-9.-]{1,10}$", symbol):
                self._send_json({"error": "Invalid ticker"}, status=400)
                return
            try:
                pdf_bytes = generate_stock_pdf(symbol)
                if not pdf_bytes:
                    self._send_json({"error": f"Failed to generate PDF for {symbol}"}, status=404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.send_header("Content-Disposition", f'attachment; filename="{symbol}_Quantitative_Analysis.pdf"')
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(pdf_bytes)
                return
            except Exception as e:
                self._send_json({"error": f"PDF generation error: {e}"}, status=500)
                return

        # API: Query Recent Stock History
        if path == "/api/stock/history":
            try:
                stock_server = os.getenv("STOCK_SERVER_HOST") or "http://localhost:8000"
                req = urllib.request.Request(f"{stock_server}/api/history")
                with urllib.request.urlopen(req, timeout=3) as res:
                    raw_hist = json.loads(res.read().decode("utf-8"))
                hist = []
                for item in raw_hist[:6]:
                    t = item.get("ticker")
                    if not t:
                        continue
                    an = item.get("analysis") or ""
                    st = item.get("stance") or (item.get("ensemble") or {}).get("stance")
                    if not st:
                        is_bull = "BULLISH" in an
                        is_bear = "BEARISH" in an
                        st = "BULLISH" if is_bull else "BEARISH" if is_bear else "NEUTRAL"
                    low = item.get("two_week_low")
                    high = item.get("two_week_high")
                    rng = f"${low:.2f} - ${high:.2f}" if low is not None and high is not None else ""
                    hist.append({
                        "symbol": t,
                        "price": item.get("current_price"),
                        "stance": st,
                        "composite_score": item.get("composite_score") or (item.get("ensemble") or {}).get("composite_score"),
                        "range": rng,
                        "news_call": item.get("news_summary") or "",
                        "raw_analysis": an,
                        "chart_url": f"/api/stock/chart?ticker={t}",
                        "market_session": item.get("market_session", "Regular"),
                        "regular_price": item.get("regular_price"),
                        "overnight_futures": item.get("overnight_futures") or "",
                        "sma_50": item.get("sma_50"),
                        "sma_200": item.get("sma_200"),
                        "rsi_14": item.get("rsi_14"),
                        "drawdown_2w_pct": item.get("drawdown_2w_pct"),
                        "exhaustion_label": item.get("exhaustion_label"),
                        "fundamentals": item.get("fundamentals"),
                        "qwen_synthesis": item.get("qwen_synthesis"),
                        "ensemble": item.get("ensemble"),
                        "thinking_process": item.get("thinking_process") or ""
                    })
                self._send_json(hist)
            except Exception:
                self._send_json([])
            return

        # API: Query Stock Analysis
        if path == "/api/stock":
            symbol = qs.get("symbol", [""])[0].strip().upper()
            symbol = {"APPL": "AAPL", "FB": "META"}.get(symbol, symbol)
            if not symbol or not re.match(r"^[A-Z0-9.-]{1,10}$", symbol):
                self._send_json({"error": "Invalid ticker symbol"}, status=400)
                return

            try:
                ensure_llm_connected()
                stock_server = os.getenv("STOCK_SERVER_HOST") or "http://localhost:8000"
                req = urllib.request.Request(f"{stock_server}/analyze/{symbol}")
                try:
                    with urllib.request.urlopen(req, timeout=60) as res:
                        data = json.loads(res.read().decode("utf-8"))
                except urllib.error.HTTPError as he:
                    self._send_json({
                        "symbol": symbol,
                        "price": None,
                        "stance": "INVALID",
                        "raw_analysis": f"Ticker '{symbol}' was not found or has no active trading data on Yahoo Finance."
                    })
                    return

                analysis_str = data.get("analysis", "")
                price = data.get("current_price")
                low = data.get("two_week_low")
                high = data.get("two_week_high")
                rng = f"${low:.2f} - ${high:.2f}" if low is not None and high is not None else ""
                local_summary = (data.get("news_summary") or "").strip()

                m_stance = re.search(r"(?:Final Operational Stance|FINAL OPERATIONAL VERDICT|Stance):\s*\*?([A-Za-z -]+)", analysis_str, re.IGNORECASE)
                stance = data.get("stance") or (data.get("ensemble") or {}).get("stance")
                if not stance:
                    stance = m_stance.group(1).strip().upper() if m_stance else ("BULLISH" if "BULLISH" in analysis_str else "BEARISH" if "BEARISH" in analysis_str else "NEUTRAL")

                self._send_json({
                    "symbol": symbol,
                    "stance": stance,
                    "composite_score": data.get("composite_score") or (data.get("ensemble") or {}).get("composite_score"),
                    "price": price,
                    "range": rng,
                    "news_call": local_summary or "Neutral / None",
                    "raw_analysis": analysis_str,
                    "chart_url": f"/api/stock/chart?ticker={symbol}",
                    "market_session": data.get("market_session", "Regular"),
                    "regular_price": data.get("regular_price"),
                    "overnight_futures": data.get("overnight_futures") or "",
                    "sma_50": data.get("sma_50"),
                    "sma_200": data.get("sma_200"),
                    "rsi_14": data.get("rsi_14"),
                    "drawdown_2w_pct": data.get("drawdown_2w_pct"),
                    "exhaustion_label": data.get("exhaustion_label"),
                    "fundamentals": data.get("fundamentals"),
                    "qwen_synthesis": data.get("qwen_synthesis"),
                    "ensemble": data.get("ensemble"),
                    "thinking_process": data.get("thinking_process") or ""
                })
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        # API: Guided Assistant Capabilities & Task Status & Flight Trackers (GET)
        if path == "/api/assistant/capabilities":
            try:
                self._send_json(get_capabilities_payload())
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if path == "/api/assistant/noiro/health":
            try:
                self._send_json(noiro_client.check_health(timeout=1.5))
            except Exception as e:
                self._send_json({"online": False, "error": str(e)}, status=500)
            return

        if path == "/api/assistant/task":
            task_id = qs.get("id", [""])[0].strip()
            task = get_task_status(task_id)
            if not task:
                self._send_json({"error": "Task not found"}, status=404)
                return
            self._send_json(task)
            return

        if path == "/api/flights/trackers":
            include_expired = qs.get("include_expired", ["0"])[0].lower() in ("1", "true", "yes")
            try:
                trackers = list_flight_trackers_structured(include_expired=include_expired)
                self._send_json({"trackers": trackers, "poll_status": get_poll_status()})
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        # API: Web Search (backward compatible)
        if path == "/api/search":
            q = qs.get("q", [""])[0].strip()
            if not q:
                self._send_json({"error": "Empty search query"}, status=400)
                return

            # Instant zero-token live weather check
            clean_q = q.strip().rstrip("?.! ")
            city = None
            for pat in [
                r"(?:weather\s+(?:in|for|at|like in)?\s*|what(?:'s| is| how's| how is)\s+(?:the\s+)?weather\s+(?:in|for|at|like in)?\s*)(.+)",
                r"(.+?)\s+weather",
            ]:
                m = re.search(pat, clean_q, re.I)
                if m:
                    raw_city = m.group(1).strip()
                    cleaned = re.sub(r"\b(today|now|currently|right now|outside|this week|tomorrow|like)\b", "", raw_city, flags=re.I).strip("?.! ,")
                    if cleaned:
                        city = cleaned
                        break

            if city:
                try:
                    w_url = f"https://wttr.in/{urllib.parse.quote(city)}?format=%l:+%C,+%t+(Feels+like+%f),+Wind:+%w,+Humidity:+%h"
                    w_req = urllib.request.Request(w_url, headers={"User-Agent": "curl/8.0"})
                    with urllib.request.urlopen(w_req, timeout=4) as w_res:
                        w_text = w_res.read().decode("utf-8").strip()
                        if w_text and "Unknown location" not in w_text:
                            self._send_json({"query": q, "result": f"🌤️ Live Weather for {city.title()}:\n{w_text}"})
                            return
                except Exception:
                    pass

            try:
                results = _ddg_search(q, max_results=5)
                search_snippets = _format_ddg(q, results)
                if not search_snippets or not results:
                    self._send_json({"query": q, "result": f"No web results found for '{q}'."})
                    return

                from datetime import datetime
                today = datetime.now().strftime("%B %d, %Y")
                sys_prompt = (
                    f"You are a real-time web search summarizer. Today is {today}. "
                    "Summarize the answer clearly and concisely based STRICTLY on the search results. "
                    "DO NOT use <think> tags. Output only the concise answer."
                )
                user_prompt = f"User Query: {q}\n\nSearch Results:\n{search_snippets}\n\nConcise Answer:"
                ans = client.chat(user_prompt, system=sys_prompt, max_tokens=600)
                clean_ans = re.sub(r"<think>.*?</think>", "", ans, flags=re.DOTALL).strip()
                self._send_json({"query": q, "result": clean_ans or ans or search_snippets})
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        # API: Guided Orion Assistant Chat & Reset & Flight Trackers (POST)
        if path == "/api/assistant/chat":
            session_id = str(body.get("session_id") or "default").strip()[:64] or "default"
            message = str(body.get("message") or "")[:MAX_MESSAGE_LEN]
            action = body.get("action") if isinstance(body.get("action"), dict) else None
            raw_persona = str(body.get("persona") or "").strip().lower()
            persona = raw_persona if raw_persona in ("orion", "noiro") else None
            if not message.strip() and not action:
                self._send_json({"error": "Provide a message or action."}, status=400)
                return
            try:
                res = handle_assistant_chat(session_id=session_id, message=message, action=action, persona=persona)
                self._send_json(res)
            except Exception as e:
                self._send_json({"status": "error", "assistant_state": "error", "message": f"Assistant error: {e}"}, status=500)
            return

        if path == "/api/assistant/reset":
            session_id = str(body.get("session_id") or "default").strip()[:64] or "default"
            reset_assistant_session(session_id)
            self._send_json({"ok": True, "session_id": session_id})
            return

        if path == "/api/assistant/noiro/speak":
            text = str(body.get("text") or "").strip()[:1500]
            mood = str(body.get("mood") or "polite_cold").strip().lower()
            if not text:
                self._send_json({"error": "Missing text."}, status=400)
                return
            if not noiro_voice.is_available():
                self._send_json({"error": "Noiro local voice engine unavailable."}, status=503)
                return
            try:
                wav_bytes = noiro_voice.synthesize_wav(text, mood=mood)
                self._send_bytes(wav_bytes, "audio/wav", status=200)
            except Exception as e:
                self._send_json({"error": f"Noiro voice error: {e}"}, status=500)
            return

        if path == "/api/flights/trackers/cancel":
            tid = str(body.get("tracker_id") or "").strip()
            if tid:
                res = cancel_flight_tracker_by_id(tid)
                self._send_json(res, status=200 if res.get("ok") else 404)
                return
            origin = str(body.get("origin") or "").strip()
            destination = str(body.get("destination") or "").strip()
            msg = cancel_flight_tracker(origin=origin, destination=destination)
            self._send_json({"ok": "Stopped" in msg, "message": msg})
            return

        if path == "/api/flights/trackers/poll":
            session_id = str(body.get("session_id") or "default").strip()[:64] or "default"
            tid = str(body.get("tracker_id") or "").strip() or None
            try:
                res = start_poll_trackers_task(session_id=session_id, tracker_id=tid)
                self._send_json(res)
            except Exception as e:
                self._send_json({"status": "error", "message": str(e)}, status=500)
            return

        self._send_json({"error": "Not Found"}, status=404)

    def do_POST(self):
        if not self._check_auth():
            self._send_json({"error": "Unauthorized"}, status=401)
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        # Read JSON body
        content_len = int(self.headers.get("Content-Length", 0))
        body = {}
        if content_len > 0:
            try:
                body = json.loads(self.rfile.read(content_len).decode("utf-8"))
            except Exception:
                pass

        # API: Select Candidate from Batch
        if path == "/api/job/select":
            job_key = body.get("job_key") or body.get("index") or body.get("company")
            if not job_key:
                self._send_json({"error": "Missing job_key or index."}, status=400)
                return
            chosen = bridge.select_candidate(job_key)
            if chosen:
                self._send_json({"status": "selected", "candidate": chosen})
            else:
                self._send_json({"error": f"Candidate '{job_key}' not found or already selected."}, status=404)
            return

        # API: Skip Candidate or Skip All Batch
        if path == "/api/job/skip":
            if body.get("skip_all"):
                bridge.skip_all_candidates()
                self._send_json({"status": "skipped_all"})
                return
            job_key = body.get("job_key")
            if not job_key:
                self._send_json({"error": "Missing job_key."}, status=400)
                return
            ok = bridge.skip_candidate(job_key)
            self._send_json({"status": "skipped", "job_key": job_key, "success": ok})
            return

        # API: Direct Apply Candidate from Batch (No Tailoring)
        if path == "/api/job/apply":
            job_key = body.get("job_key")
            if not job_key:
                self._send_json({"error": "Missing job_key."}, status=400)
                return
            chosen = bridge.apply_candidate(job_key)
            if not chosen:
                self._send_json({"error": f"Candidate '{job_key}' not found or already processed."}, status=404)
                return
            record_job_history(
                {
                    "job_key": chosen.get("job_key", job_key),
                    "company": chosen.get("company", ""),
                    "title": chosen.get("title", ""),
                    "location": chosen.get("location", ""),
                    "apply_url": chosen.get("url", ""),
                    "stage": "direct_apply",
                },
                "applied",
            )
            self._send_json({"status": "applied", "job_key": chosen.get("job_key", job_key), "candidate": chosen})
            return

        # API: Archive Current Stage 2 PDFs into output/saved/
        if path == "/api/job/save_copy":
            job = bridge.get_pending_job()
            if not job:
                self._send_json({"error": "No pending Stage 2 application to save."}, status=409)
                return
            status_code, payload = archive_job_pdfs(job, bridge_obj=bridge)
            self._send_json(payload, status=status_code)
            return

        # API: Resolve Job Bridge (Approve / Skip)
        if path == "/api/job/resolve":
            approved = bool(body.get("approved", False))
            job = bridge.get_pending_job()

            if approved and job:
                result = finalize_tailored_approval(job, open_desktop=True, bridge_obj=bridge)
                self._send_json(result)
            else:
                if job:
                    # Record in persistent history as skipped
                    record_job_history(job, "skipped")

                bridge.resolve_approval(False)
                self._send_json({"status": "resolved", "approved": False, "message": "Job skipped."})
            return

        # API: Supply Missing Location (and Optional Description) When Scraper Cannot Detect It
        if path == "/api/job/location":
            location = (body.get("location") or "").strip()
            description = (body.get("description") or "").strip()
            skipped = bool(body.get("skipped", False))
            ok = bridge.submit_location_input(location=location, description=description, skipped=skipped)
            if not ok:
                self._send_json({"error": "No pending location request"}, status=409)
            else:
                self._send_json({"status": "submitted", "location": location, "skipped": skipped})
            return

        # API: Launch One-Time Interactive Simplify Login Window
        if path == "/api/simplify/login":
            _, status_code, payload = start_simplify_login_async()
            self._send_json(payload, status=status_code)
            return

        # API: Manually Retry Tailored Resume Upload to Simplify
        if path == "/api/simplify/upload":
            job_key = (body.get("job_key") or "").strip()
            resume_pdf = (body.get("resume_pdf") or "").strip()
            status_code, payload = retry_simplify_upload(job_key=job_key, resume_pdf=resume_pdf)
            self._send_json(payload, status=status_code)
            return

        # API: Start Headless Job Search Pipeline (No Terminal)
        if path == "/api/job/start":
            mode = body.get("mode", "scrape")
            url = body.get("url", "").strip()
            company = body.get("company", "").strip()
            title = body.get("title", "").strip()
            seasons = body.get("seasons", "all").strip()
            locations = body.get("locations", "all").strip()
            roles = body.get("roles", "all").strip()
            location = (body.get("location") or "").strip()
            description = (body.get("description") or "").strip()

            success, pid, msg = launch_job_pipeline(
                mode=mode,
                url=url,
                company=company,
                title=title,
                seasons=seasons,
                locations=locations,
                roles=roles,
                location=location,
                description=description,
            )
            if success:
                self._send_json({"status": "started", "pid": pid, "message": msg})
            else:
                self._send_json({"error": msg}, status=500)
            return

        # API: Remove Job from History (Unlocks for reapplication)
        if path == "/api/job/history/remove":
            job_key = body.get("job_key", "").strip()
            if not job_key:
                self._send_json({"error": "Missing job_key"}, status=400)
                return
            remove_from_job_history(job_key)
            self._send_json({"status": "removed", "job_key": job_key, "message": "Job removed from history."})
            return

        # API: Reapply to Job (Unlock and optionally launch manual tailoring pipeline)
        if path == "/api/job/history/reapply":
            job_key = body.get("job_key", "").strip()
            company = body.get("company", "").strip()
            title = body.get("title", "").strip()
            apply_url = body.get("apply_url", "").strip()

            if not job_key:
                self._send_json({"error": "Missing job_key"}, status=400)
                return

            remove_from_job_history(job_key)

            if apply_url and apply_url != "N/A":
                success, pid, msg = launch_job_pipeline(mode="manual", url=apply_url, company=company, title=title)
                self._send_json({
                    "status": "reapplying",
                    "job_key": job_key,
                    "pid": pid,
                    "message": f"Job unlocked. Started tailoring pipeline for {company}."
                })
            else:
                self._send_json({
                    "status": "unlocked",
                    "job_key": job_key,
                    "message": f"Job unlocked from history. Ready for reapplication."
                })
            return

        # API: Discover / Fetch Cached Contacts & Emails for an Applied Job
        if path == "/api/job/contacts":
            job_key = (body.get("job_key") or "").strip()
            force_refresh = bool(body.get("force_refresh", False))
            if not job_key:
                self._send_json({"ok": False, "error": "Missing job_key"}, status=400)
                return

            clean_key = job_key.lower()
            with _CONTACTS_META_LOCK:
                key_lock = _CONTACTS_INFLIGHT_LOCKS.setdefault(clean_key, threading.Lock())

            with key_lock:
                history = get_job_history()
                entry = next(
                    (
                        item
                        for item in history.get("applied", [])
                        if (item.get("job_key") or "").strip().lower() == clean_key
                    ),
                    None,
                )
                if not entry:
                    self._send_json({"ok": False, "error": "Applied job not found"}, status=404)
                    return

                raw_loc = (entry.get("location") or body.get("location") or "").strip()
                effective_loc = resolve_effective_location(
                    raw_loc,
                    apply_url=entry.get("apply_url") or "",
                    description_excerpt=entry.get("description_excerpt") or "",
                )
                placeholder_locs = {"", "n/a", "remote / specified", "anywhere", "all"}
                location_upgraded = (
                    raw_loc.lower() in placeholder_locs
                    and bool(effective_loc)
                    and effective_loc.lower() not in placeholder_locs
                )

                if (
                    not force_refresh
                    and not location_upgraded
                    and entry.get("outreach_cached_at") is not None
                    and (entry.get("contacts") or [])
                ):
                    schema_ver = int(entry.get("outreach_schema_version") or 1)
                    if schema_ver < 2:
                        migrated = reprocess_cached_contacts(entry)
                        save_job_contacts(
                            job_key=entry["job_key"],
                            company_domain=migrated.get("company_domain"),
                            contacts=migrated.get("contacts") or [],
                            outreach_emails=migrated.get("outreach_emails") or [],
                            outreach_schema_version=int(migrated.get("outreach_schema_version") or 2),
                            preserve_cached_at=True,
                            location=effective_loc or None,
                        )
                        self._send_json({
                            "ok": True,
                            "job_key": entry["job_key"],
                            "location": effective_loc or entry.get("location"),
                            "company_domain": migrated.get("company_domain"),
                            "outreach_cached_at": entry["outreach_cached_at"],
                            "outreach_emails": migrated.get("outreach_emails") or [],
                            "contacts": migrated.get("contacts") or [],
                            "outreach_schema_version": int(migrated.get("outreach_schema_version") or 2),
                            "cached": True,
                        })
                        return

                    self._send_json({
                        "ok": True,
                        "job_key": entry["job_key"],
                        "location": effective_loc or entry.get("location"),
                        "company_domain": entry.get("company_domain"),
                        "outreach_cached_at": entry["outreach_cached_at"],
                        "outreach_emails": entry.get("outreach_emails") or [],
                        "contacts": entry.get("contacts") or [],
                        "outreach_schema_version": schema_ver,
                        "cached": True,
                    })
                    return

                if force_refresh:
                    now_mono = time.monotonic()
                    with _CONTACTS_META_LOCK:
                        last_ts = _CONTACTS_REFRESH_COOLDOWN.get(clean_key, 0.0)
                        if now_mono - last_ts < 15.0:
                            self._send_json(
                                {"ok": False, "error": "Please wait 15s between forced refreshes."},
                                status=429,
                            )
                            return
                        _CONTACTS_REFRESH_COOLDOWN[clean_key] = now_mono

                try:
                    discovered = discover_contacts_for_job(
                        company=entry.get("company", ""),
                        title=entry.get("title", ""),
                        location=effective_loc,
                        apply_url=entry.get("apply_url", ""),
                        team_keywords=entry.get("team_keywords") or [],
                        description_excerpt=entry.get("description_excerpt") or "",
                    )
                except OutreachDiscoveryError as exc:
                    self._send_json(
                        {"ok": False, "error": str(exc), "code": exc.code},
                        status=exc.status_code,
                    )
                    return
                except Exception as exc:
                    self._send_json(
                        {"ok": False, "error": f"Unexpected contact discovery error: {exc}"},
                        status=500,
                    )
                    return

                schema_ver = int(discovered.get("outreach_schema_version") or 2)
                discovered_contacts = discovered.get("contacts") or []
                outreach_emails = discovered.get("outreach_emails") or []
                persisted_loc = discovered.get("resolved_location") or effective_loc or None
                updated = None
                if discovered_contacts:
                    updated = save_job_contacts(
                        job_key=entry["job_key"],
                        company_domain=discovered.get("company_domain"),
                        contacts=discovered_contacts,
                        outreach_emails=outreach_emails,
                        outreach_schema_version=schema_ver,
                        location=persisted_loc,
                    )
                self._send_json({
                    "ok": True,
                    "job_key": entry["job_key"],
                    "location": persisted_loc or entry.get("location"),
                    "company_domain": discovered.get("company_domain"),
                    "outreach_cached_at": (updated or {}).get("outreach_cached_at") or int(time.time()),
                    "outreach_emails": outreach_emails,
                    "contacts": discovered_contacts,
                    "outreach_schema_version": schema_ver,
                    "cached": False,
                })
                return

        # API: Sync Job History to Google Calendar (Single Sync Event)
        if path == "/api/job/calendar/sync":
            try:
                from actions.calendar_job_sync import push_job_sync_to_calendar
                res = push_job_sync_to_calendar()
                self._send_json(res)
            except Exception as e:
                self._send_json({"status": "error", "message": str(e)}, status=500)
            return

        # API: Pull Job History from Google Calendar (Single Sync Event)
        if path == "/api/job/calendar/pull":
            try:
                from actions.calendar_job_sync import pull_job_sync_from_calendar
                res = pull_job_sync_from_calendar()
                self._send_json(res)
            except Exception as e:
                self._send_json({"status": "error", "message": str(e)}, status=500)
            return

        # API: Direct Import / Paste of applied_jobs.json
        if path == "/api/job/applied_raw":
            raw_input = body.get("keys") or body.get("applied_keys") or body.get("content")
            if isinstance(raw_input, str):
                try:
                    raw_input = json.loads(raw_input)
                except Exception:
                    raw_input = [x.strip() for x in raw_input.splitlines() if x.strip()]
            if not isinstance(raw_input, list):
                self._send_json({"error": "Invalid payload. Expected a JSON list of job keys."}, status=400)
                return
            try:
                from actions.calendar_job_sync import import_applied_keys
                res = import_applied_keys(raw_input)
                self._send_json(res)
            except Exception as e:
                self._send_json({"status": "error", "message": str(e)}, status=500)
            return

        # API: Stop Headless Job Search Pipeline
        if path == "/api/job/stop":
            status_file = Path.home() / ".orion_job_status.json"
            if status_file.exists():
                try:
                    data = json.loads(status_file.read_text(encoding="utf-8"))
                    pid = data.get("pid")
                    if pid:
                        try:
                            os.kill(pid, 15)
                        except OSError:
                            pass
                    data["running"] = False
                    data["status_text"] = "Pipeline stopped by user."
                    status_file.write_text(json.dumps(data))
                except Exception:
                    pass
            self._send_json({"status": "stopped"})
            return


        # API: Guided Orion Assistant Chat & Reset & Flight Trackers (POST)
        if path == "/api/assistant/chat":
            session_id = str(body.get("session_id") or "default").strip()[:64] or "default"
            message = str(body.get("message") or "")[:MAX_MESSAGE_LEN]
            action = body.get("action") if isinstance(body.get("action"), dict) else None
            raw_persona = str(body.get("persona") or "").strip().lower()
            persona = raw_persona if raw_persona in ("orion", "noiro") else None
            if not message.strip() and not action:
                self._send_json({"error": "Provide a message or action."}, status=400)
                return
            try:
                res = handle_assistant_chat(session_id=session_id, message=message, action=action, persona=persona)
                self._send_json(res)
            except Exception as e:
                self._send_json({"status": "error", "assistant_state": "error", "message": f"Assistant error: {e}"}, status=500)
            return

        if path == "/api/assistant/reset":
            session_id = str(body.get("session_id") or "default").strip()[:64] or "default"
            reset_assistant_session(session_id)
            self._send_json({"ok": True, "session_id": session_id})
            return

        if path == "/api/assistant/noiro/speak":
            text = str(body.get("text") or "").strip()[:1500]
            mood = str(body.get("mood") or "polite_cold").strip().lower()
            if not text:
                self._send_json({"error": "Missing text."}, status=400)
                return
            if not noiro_voice.is_available():
                self._send_json({"error": "Noiro local voice engine unavailable."}, status=503)
                return
            try:
                wav_bytes = noiro_voice.synthesize_wav(text, mood=mood)
                self._send_bytes(wav_bytes, "audio/wav", status=200)
            except Exception as e:
                self._send_json({"error": f"Noiro voice error: {e}"}, status=500)
            return

        if path == "/api/flights/trackers/cancel":
            tid = str(body.get("tracker_id") or "").strip()
            if tid:
                res = cancel_flight_tracker_by_id(tid)
                self._send_json(res, status=200 if res.get("ok") else 404)
                return
            origin = str(body.get("origin") or "").strip()
            destination = str(body.get("destination") or "").strip()
            msg = cancel_flight_tracker(origin=origin, destination=destination)
            self._send_json({"ok": "Stopped" in msg, "message": msg})
            return

        if path == "/api/flights/trackers/poll":
            session_id = str(body.get("session_id") or "default").strip()[:64] or "default"
            tid = str(body.get("tracker_id") or "").strip() or None
            try:
                res = start_poll_trackers_task(session_id=session_id, tracker_id=tid)
                self._send_json(res)
            except Exception as e:
                self._send_json({"status": "error", "message": str(e)}, status=500)
            return

        self._send_json({"error": "Not Found"}, status=404)

    def log_message(self, format, *args):
        # Keep stdout clean; only log errors or non-200 responses
        if len(args) >= 2 and str(args[1]) not in ["200", "304"]:
            sys.stderr.write(f"[Dashboard] {format % args}\n")


def run_server(host=None, port=None):
    host = host or os.getenv("DASHBOARD_HOST") or _config.get("dashboard_host") or "0.0.0.0"
    port = port or PORT
    server = ThreadingHTTPServer((host, port), DashboardRequestHandler)
    print("\n" + "=" * 60)
    print("🚀 ORION COMPANION DASHBOARD ONLINE")
    print("=" * 60)
    print(f"🖥️  Local URL:            http://127.0.0.1:{port}/?token={AUTH_TOKEN}")
    if TAILSCALE_IP:
        print(f"📱  Phone / Tailscale:    http://{TAILSCALE_IP}:{port}/?token={AUTH_TOKEN}")
    else:
        print("📱  Phone / Tailscale:    (Tailscale IP not configured or detected)")
    print("=" * 60)
    print("🔑 Token configured via config/api_keys.json or .env")
    print("✨ Automatically adapts between Desktop Command View & Mobile View\n")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n🔴 Dashboard shutting down...")
        server.server_close()


if __name__ == "__main__":
    run_server()
