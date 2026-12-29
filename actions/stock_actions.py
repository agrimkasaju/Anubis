import os
import re
import shutil
import subprocess
import time
import webbrowser
import requests

def open_dashboard():
    """Reliably opens the stock dashboard in native Vivaldi (or OS browser)."""
    from core.noiro_tools import open_url_in_native_browser

    ok, reason = open_url_in_native_browser(
        STOCK_SERVER_URL, allow_local=True, dedupe_sec=5.0
    )
    if not ok:
        print(f"[StockAction] ⚠️ Failed to auto-launch browser: {reason}")

import time

def is_llm_alive(url: str, timeout: float = 1.5) -> bool:
    try:
        r = requests.get(url, timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False

from config import get_config

_cfg = get_config()
REMOTE_LLM_HOST = str(os.getenv("REMOTE_LLM_HOST") or _cfg.get("remote_llm_host") or "").strip()
REMOTE_LLM_USER = str(os.getenv("REMOTE_LLM_USER") or _cfg.get("remote_llm_user") or os.getenv("USER") or "root").strip()
STOCK_SERVER_URL = os.getenv("STOCK_SERVER_HOST") or "http://localhost:8000"


def ensure_llm_connected() -> bool:
    """
    Automates connect-llm: bridges local 127.0.0.1:8080 to configured remote LLM server.
    If the remote server is down or not configured, skips gracefully.
    """
    if is_llm_alive("http://127.0.0.1:8080/v1/models"):
        return True

    if not REMOTE_LLM_HOST:
        return False

    remote_url = f"http://{REMOTE_LLM_HOST}/v1/models"
    if not is_llm_alive(remote_url, timeout=1.5):
        print(f"[StockAction] ⚠️ Remote LLM at {REMOTE_LLM_HOST} is offline. Skipping LLM connect.")
        return False

    print(f"[StockAction] 🔗 Automating connect-llm: bridging 127.0.0.1:8080 to {REMOTE_LLM_HOST}...")
    remote_ip, remote_port = REMOTE_LLM_HOST.split(":") if ":" in REMOTE_LLM_HOST else (REMOTE_LLM_HOST, "8080")
    try:
        if shutil.which("socat"):
            subprocess.Popen(
                ["socat", "TCP-LISTEN:8080,fork,reuseaddr,bind=127.0.0.1", f"TCP:{REMOTE_LLM_HOST}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                preexec_fn=os.setpgrp
            )
        else:
            subprocess.Popen(
                ["ssh", "-f", "-N", "-L", f"8080:127.0.0.1:{remote_port}", f"{REMOTE_LLM_USER}@{remote_ip}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                preexec_fn=os.setpgrp
            )

        for _ in range(10):
            time.sleep(0.2)
            if is_llm_alive("http://127.0.0.1:8080/v1/models"):
                print("[StockAction] ✅ Local-LLM connection established on 127.0.0.1:8080.")
                return True
    except Exception as e:
        print(f"[StockAction] ⚠️ Failed to auto-connect LLM tunnel: {e}")
    return False

def fetch_stock_analysis_data(symbol: str, launch_browser: bool = False) -> tuple[dict | None, str | None]:
    """
    Normalizes the ticker, ensures local-LLM tunnel connectivity, optionally launches
    the stock dashboard, and fetches raw JSON analysis from the stock analyzer service.
    """
    raw_sym = (symbol or "").upper().strip()
    ticker = {"APPL": "AAPL", "FB": "META"}.get(raw_sym, raw_sym)
    if not ticker:
        return None, "Please provide a valid stock ticker symbol (e.g., NVDA or AAPL)."

    # 1. Automate connect-llm to link stock analyzer to local-LLM
    ensure_llm_connected()

    # 2. Trigger the dashboard popup using xdg-open (skipped for headless/dashboard calls)
    if launch_browser:
        open_dashboard()

    # 3. Query the Docker microservice
    try:
        response = requests.get(f"{STOCK_SERVER_URL}/analyze/{ticker}", timeout=120)
        if response.status_code == 200:
            return response.json(), None
        if "currentTradingPeriod" in response.text or "not found" in response.text.lower():
            return (
                None,
                f"Ticker '{ticker}' was not found or has no active trading data on Yahoo Finance. Please check the spelling (e.g. AAPL for Apple).",
            )
        return None, f"Sir, the stock analyzer returned an error: {response.text}"
    except requests.exceptions.Timeout:
        return None, "Sir, the quantitative reasoning model timed out while evaluating the chart."
    except requests.exceptions.ConnectionError:
        return None, "Sir, the stock analyzer Docker container is offline. Please make sure the container is running."
    except Exception as e:
        return None, f"An unexpected error occurred: {str(e)}"


def get_stock_analysis(symbol: str = "", launch_browser: bool = True) -> str:
    """
    Calls the Docker microservice, optionally launches the web dashboard,
    and returns the spoken analysis back to Orion.
    When called with an empty symbol and launch_browser=True, opens the Stock Analyzer web app.
    """
    if not (symbol or "").strip() and launch_browser:
        ensure_llm_connected()
        open_dashboard()
        return "Opened the Stock Analyzer web app in your browser, sir. Let me know which ticker you'd like to analyze."

    data, err = fetch_stock_analysis_data(symbol, launch_browser=launch_browser)
    if err is not None or data is None:
        return err or "An unexpected error occurred: empty stock analyzer response."

    analysis_text = data.get("analysis", "")

    # Extract Final Operational Stance
    m = re.search(
        r"(?:Final Operational Stance|FINAL OPERATIONAL VERDICT|Operational Stance|Stance)\s*[:\*]+\s*\*?([A-Za-z -]+)",
        analysis_text,
        re.IGNORECASE
    )
    if m:
        raw_stance = m.group(1).strip().upper()
        final_stance = raw_stance.split()[0] if raw_stance else "NEUTRAL"
    elif "BULLISH" in analysis_text.upper():
        final_stance = "BULLISH"
    elif "BEARISH" in analysis_text.upper():
        final_stance = "BEARISH"
    else:
        final_stance = "NEUTRAL"

    local_summary = (data.get("news_summary") or "").strip()
    stance_line = ""
    lines = [l.strip() for l in local_summary.splitlines() if l.strip()]
    for idx, line in enumerate(lines):
        if "Directional Stance" in line:
            if (line.endswith(":") or line.endswith(":-")) and idx + 1 < len(lines):
                stance_line = f"{line} {lines[idx+1]}"
            else:
                stance_line = line
            break
        elif "UP (" in line or "DOWN (" in line or "NEUTRAL" in line:
            stance_line = line
            break
    if not stance_line and lines:
        stance_line = lines[-1]

    ensemble = data.get("ensemble") if isinstance(data.get("ensemble"), dict) else {}
    qwen_syn = data.get("qwen_synthesis") if isinstance(data.get("qwen_synthesis"), dict) else {}
    exit_strat = data.get("exit_strategy") if isinstance(data.get("exit_strategy"), dict) else {}
    trail = data.get("trailing_stop_level") if data.get("trailing_stop_level") is not None else exit_strat.get("trailing_stop_level")
    inval = data.get("hard_invalidation_level") if data.get("hard_invalidation_level") is not None else exit_strat.get("hard_invalidation_level")
    t1 = data.get("profit_target_t1") if data.get("profit_target_t1") is not None else exit_strat.get("profit_target_t1")
    t2 = data.get("profit_target_t2") if data.get("profit_target_t2") is not None else exit_strat.get("profit_target_t2")

    regime_mode = ensemble.get("regime_mode") or data.get("regime_mode")
    is_dip = data.get("is_dip_regime") if data.get("is_dip_regime") is not None else ensemble.get("is_dip_regime")
    dip_legitimacy = qwen_syn.get("dip_buying_legitimacy") or ensemble.get("dip_buying_legitimacy")
    exhaustion = data.get("exhaustion_label")

    level_parts: list[str] = []
    if data.get("macro_regime"):
        level_parts.append(f"Regime: {data['macro_regime']}")
    if regime_mode:
        level_parts.append(f"Regime Mode: {regime_mode}")
    if is_dip is not None:
        level_parts.append(f"Dip Regime (is_dip_regime): {'ACTIVE' if is_dip else 'INACTIVE'}")
    if dip_legitimacy:
        level_parts.append(f"Dip Legitimacy: {dip_legitimacy}")
    if exhaustion:
        level_parts.append(f"Exhaustion: {exhaustion}")
    if data.get("rsi_14") is not None:
        level_parts.append(f"RSI(14): {data['rsi_14']}")
    if data.get("drawdown_2w_pct") is not None:
        level_parts.append(f"2W Drawdown: {data['drawdown_2w_pct']}%")
    if trail is not None:
        level_parts.append(f"Trailing Stop: ${float(trail):.2f}")
    if inval is not None:
        level_parts.append(f"Hard Invalidation: ${float(inval):.2f}")
    if t1 is not None:
        t_str = f"Targets: T1 ${float(t1):.2f}"
        if t2 is not None:
            t_str += f" / T2 ${float(t2):.2f}"
        level_parts.append(t_str)
    levels_block = f"KEY LEVELS: {' | '.join(level_parts)}\n" if level_parts else ""

    raw_catalysts = qwen_syn.get("key_catalysts") if isinstance(qwen_syn.get("key_catalysts"), list) else []
    cat_bullets = [f"  - {str(c).strip()}" for c in raw_catalysts[:4] if str(c).strip()]
    if cat_bullets:
        catalysts_block = "KEY NEWS CATALYSTS:\n" + "\n".join(cat_bullets) + "\n"
    elif local_summary:
        catalysts_block = f"KEY NEWS CATALYSTS:\n{local_summary[:900]}\n"
    else:
        catalysts_block = ""

    news_source_label = data.get("news_source", "LOCAL MODEL").upper()
    return (
        f"=== Stock Analysis for {data['ticker']} ===\n"
        f"Current Price: ${data['current_price']:.2f} (2-Week Range: ${data['two_week_low']:.2f} - ${data['two_week_high']:.2f})\n"
        f"{levels_block}"
        f"FINAL OPERATIONAL VERDICT: {final_stance}\n"
        f"{news_source_label} NEWS CALL: {stance_line or 'Neutral / No news'}\n"
        f"{catalysts_block}"
        f"NOTICE FOR ORION: Your final spoken recommendation MUST be '{final_stance}'. Do NOT recommend buying if the final stance is BEARISH or WAIT.\n"
        f"-----------------------------------\n"
        f"{analysis_text}"
    )