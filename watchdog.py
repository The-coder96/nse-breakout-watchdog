"""
LIVE INTRADAY BREAKOUT WATCHDOG (STOCKS & SECTORS) + JOURNAL & SQUEEZE RADAR SYNC
==================================================================================
Reads watchlist.json and checks live prices.
If a Stock OR Sector crosses its multi-year ATH:
1. Exits silently on weekends and Indian market holidays (XBOM calendar).
2. Launches Playwright (only on trigger) and logs into TradingView.
3. Captures a crisp native TradingView 1W chart snapshot (Ctrl+Alt+S -> Camera -> Clean DOM fallback).
4. Sends the alert + attached PNG chart + clean embed-free link to the routed Discord webhook.
5. Clears triggered symbols from both watchlist.json and alert_history.json.
6. Logs confirmed live breakouts to journal.json, adds them to Breakout_Journal,
   and removes them from Squeeze_Radar in the same Google Sheets sync.
7. Refreshes live current_price & current_pct for active OPEN trades in journal.json
   every 15 minutes for the live Cloudflare dashboard (without touching EOD SL/exit fields).
"""

import os
import sys
import math
import json
import warnings
import traceback
import requests
from datetime import datetime, timedelta, timezone
import yfinance as yf
from tvDatafeed import TvDatafeed, Interval
from playwright.sync_api import sync_playwright

try:
    import exchange_calendars as xcals
except ImportError:
    xcals = None

try:
    import holidays
except ImportError:
    holidays = None

warnings.filterwarnings("ignore")
IST = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")
PROJECT_NAME = "NSE Breakout Watchdog"

# ==============================================================================
# HOLIDAY INTERCEPTOR & JOURNAL SETTINGS (EASY TOGGLES)
# ==============================================================================
ENABLE_HOLIDAY_INTERCEPTOR = True  # True: exit silently on weekends & NSE/BSE holidays | False: bypass for manual testing
EXTRA_NSE_HOLIDAYS = set()         # Optional ad-hoc closures in "YYYY-MM-DD" format, e.g. {"2026-01-15"}

ENABLE_JOURNAL_ENGINE = True       # True: log confirmed breakouts to journal.json + Google Sheets
ENABLE_LIVE_JOURNAL_PRICES = True  # True: refresh current_price & current_pct of OPEN trades in journal.json every 15m
STOCK_INITIAL_SL_PCT = 8.0         # Must match test.py
SECTOR_INITIAL_SL_PCT = 4.0        # Must match test.py

# ==============================================================================
# SECURE DISCORD WEBHOOK & AUTH CONFIGURATION
# ==============================================================================
DISCORD_STOCK_WEBHOOK = os.environ.get("DISCORD_WEBHOOK")
DISCORD_SECTOR_WEBHOOK = os.environ.get("DISCORD_SECTOR_WEBHOOK")
DISCORD_BUG_WEBHOOK = os.environ.get("DISCORD_BUG_WEBHOOK")
GSHEET_WEBHOOK_URL = os.environ.get("GSHEET_WEBHOOK_URL", "").strip()
TV_USERNAME = os.environ.get("TV_USERNAME")
TV_PASSWORD = os.environ.get("TV_PASSWORD")
WATCHLIST_FILE = "watchlist.json"
ALERT_HISTORY_FILE = "alert_history.json"
JOURNAL_FILE = "journal.json"

# ==============================================================================
# 🚨 DISCORD UNIVERSAL ERROR REPORTER
# ==============================================================================
def send_error_to_discord(error_msg, context="Watchdog"):
    if not DISCORD_BUG_WEBHOOK:
        print(f"[-] DISCORD_BUG_WEBHOOK not configured. Suppressing bug report for: {context}")
        return

    tag = f"🚨 [{PROJECT_NAME} Error - {context}]"
    trace_text = str(error_msg).strip()
    if len(trace_text) > 1650:
        trace_text = trace_text[-1650:]

    server_url = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    log_line = f"\n🔗 **Inspect Log:** <{server_url}/{repo}/actions/runs/{run_id}>" if (server_url and repo and run_id) else ""

    discord_message = f"{tag}\n```\n{trace_text}\n```{log_line}"

    try:
        requests.post(DISCORD_BUG_WEBHOOK, json={"content": discord_message}, timeout=10)
    except Exception as e:
        print(f"[-] Failed to push bug report to Discord: {e}")

def to_crores_or_none(val):
    if val is None:
        return None
    try:
        return round(float(val) / 10_000_000.0, 2)
    except (TypeError, ValueError):
        return None

def round_or_none(val, digits=2):
    if val is None:
        return None
    try:
        return round(float(val), digits)
    except (TypeError, ValueError):
        return None

# ==============================================================================
# 📅 INDIAN STOCK MARKET HOLIDAY INTERCEPTOR
# ==============================================================================
def get_indian_market_status(date_str):
    date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
    if date_obj.weekday() >= 5:
        return {"is_weekend": True, "is_open": False, "reason": "Weekend"}

    if date_str in EXTRA_NSE_HOLIDAYS:
        return {"is_weekend": False, "is_open": False, "reason": "a custom NSE holiday override"}

    if xcals is None:
        msg = "Missing dependency: 'exchange-calendars' is not installed. Skipping holiday check."
        print(f"⚠️ {msg}")
        send_error_to_discord(msg, context="Watchdog Holiday Interceptor")
        return {"is_weekend": False, "is_open": True, "reason": None}

    try:
        in_cal = xcals.get_calendar("XBOM")
        in_open = bool(in_cal.is_session(date_str))
    except Exception:
        send_error_to_discord(traceback.format_exc(), context="Watchdog Holiday Interceptor (XBOM)")
        return {"is_weekend": False, "is_open": True, "reason": None}

    in_reason = "an Indian market holiday"
    if not in_open and holidays is not None:
        try:
            in_holidays = holidays.country_holidays("IN", subdiv="MH")
            in_reason = in_holidays.get(date_obj) or "an Indian market holiday"
        except Exception:
            pass

    return {
        "is_weekend": False,
        "is_open": in_open,
        "reason": in_reason
    }

# ==============================================================================
# ALERT HISTORY CLEANUP & SQUEEZE RADAR BUILDER
# ==============================================================================
def load_alert_history():
    if not os.path.exists(ALERT_HISTORY_FILE):
        return {}
    try:
        with open(ALERT_HISTORY_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def clear_from_alert_history(tv_symbols):
    if not tv_symbols or not os.path.exists(ALERT_HISTORY_FILE):
        return

    try:
        with open(ALERT_HISTORY_FILE, "r") as f:
            history = json.load(f)

        if not isinstance(history, dict):
            return

        removed = []
        for tv_sym in tv_symbols:
            if tv_sym in history:
                del history[tv_sym]
                removed.append(tv_sym)

        if removed:
            with open(ALERT_HISTORY_FILE, "w") as f:
                json.dump(history, f, indent=4)
            print(f"[+] Cleared {len(removed)} broken-out symbol(s) from {ALERT_HISTORY_FILE}: {', '.join(removed)}")
    except Exception as e:
        print(f"[-] Failed to update {ALERT_HISTORY_FILE}: {e}")
        send_error_to_discord(traceback.format_exc(), context="Updating alert_history.json")

def build_squeeze_radar_rows(watchlist_items, history, updated_str):
    rows = []
    hist_map = history if isinstance(history, dict) else {}
    sorted_items = sorted(watchlist_items or [], key=lambda x: float(x.get("distance_pct", 999)))

    for item in sorted_items:
        tv_sym = item.get("tv_symbol", "")
        rec = hist_map.get(tv_sym, {}) if tv_sym else {}
        days_in_zone = int(rec.get("days_in_zone", 1) or 1)
        first_alert_date = rec.get("first_alert_date", "")
        reentered = bool(rec.get("reentered_today", False))

        if reentered:
            status_label = "Re-entered"
        elif days_in_zone <= 1:
            status_label = "Day 1 (New)"
        else:
            status_label = "Active"

        is_stock = (item.get("item_type") == "STOCK")
        formatted_symbol = tv_sym.replace(":", "%3A")
        tv_link = f"https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval=1W" if tv_sym else ""

        rows.append({
            "symbol": item.get("symbol", ""),
            "tv_symbol": tv_sym,
            "item_type": item.get("item_type", "STOCK"),
            "status": status_label,
            "days_in_zone": days_in_zone,
            "current_price": round(float(item.get("current_price", 0) or 0), 2),
            "target": round(float(item.get("target", 0) or 0), 2),
            "distance_pct": round(float(item.get("distance_pct", 0) or 0), 2),
            "lh_date": item.get("lh_date", ""),
            "age_years": round(float(item.get("age_years", 0) or 0), 2),
            "first_alert_date": first_alert_date,
            "total_revenue_cr": to_crores_or_none(item.get("total_revenue")) if is_stock else None,
            "net_income_cr": to_crores_or_none(item.get("net_income")) if is_stock else None,
            "ebitda_cr": to_crores_or_none(item.get("ebitda")) if is_stock else None,
            "eps": round_or_none(item.get("eps")) if is_stock else None,
            "tv_link": tv_link,
            "last_updated": updated_str
        })
    return rows

# ==============================================================================
# 📒 BREAKOUT PERFORMANCE JOURNAL LOGGER & GOOGLE SHEETS SYNC
# ==============================================================================
def empty_journal():
    return {
        "meta": {
            "last_updated": None,
            "last_scorecard_month": None
        },
        "monthly_funnel": {},
        "trades": [],
        "monthly_scorecards": []
    }

def load_journal():
    if not os.path.exists(JOURNAL_FILE):
        return empty_journal()
    try:
        with open(JOURNAL_FILE, "r") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return empty_journal()
        data.setdefault("meta", {"last_updated": None, "last_scorecard_month": None})
        data.setdefault("monthly_funnel", {})
        data.setdefault("trades", [])
        data.setdefault("monthly_scorecards", [])
        return data
    except Exception as e:
        print(f"[-] Failed to read {JOURNAL_FILE}: {e}")
        send_error_to_discord(traceback.format_exc(), context="Watchdog Reading journal.json")
        return empty_journal()

def save_journal(journal):
    try:
        with open(JOURNAL_FILE, "w") as f:
            json.dump(journal, f, indent=4)
        print(f"[+] Saved {len(journal.get('trades', []))} breakout trade(s) to {JOURNAL_FILE}.")
    except Exception as e:
        print(f"[-] Failed to write {JOURNAL_FILE}: {e}")
        send_error_to_discord(traceback.format_exc(), context="Watchdog Saving journal.json")

def ensure_funnel_month(journal, month_key):
    funnel = journal.setdefault("monthly_funnel", {})
    if month_key not in funnel or not isinstance(funnel[month_key], dict):
        funnel[month_key] = {
            "stock_squeezes": [],
            "sector_squeezes": [],
            "stock_breakouts": [],
            "sector_breakouts": []
        }
    else:
        for k in ["stock_squeezes", "sector_squeezes", "stock_breakouts", "sector_breakouts"]:
            funnel[month_key].setdefault(k, [])
    return funnel[month_key]

def sync_journal_to_gsheet(journal, squeeze_radar=None):
    if not GSHEET_WEBHOOK_URL:
        print("[*] GSHEET_WEBHOOK_URL not configured. Skipping Google Sheets sync.")
        return

    payload = {
        "action": "sync_all",
        "trades": journal.get("trades", []),
        "monthly_scorecards": journal.get("monthly_scorecards", [])
    }
    if squeeze_radar is not None:
        payload["squeeze_radar"] = squeeze_radar

    try:
        res = requests.post(GSHEET_WEBHOOK_URL, json=payload, timeout=25)
        if res.status_code in [200, 201, 204]:
            sq_msg = f" and {len(squeeze_radar)} active squeeze(s)" if squeeze_radar is not None else ""
            print(f"[+] Synced {len(payload['trades'])} trade(s){sq_msg} to Google Sheets.")
        else:
            send_error_to_discord(
                f"Google Sheets webhook returned {res.status_code}: {res.text[:500]}",
                context="Watchdog Google Sheets Sync"
            )
    except Exception as e:
        print(f"[-] Watchdog Google Sheets sync failed: {e}")
        send_error_to_discord(traceback.format_exc(), context="Watchdog Google Sheets Sync")

def log_breakouts_to_journal(triggered_items, remaining_items):
    if not triggered_items:
        return

    ist_now = datetime.now(tz=IST)
    today_str = ist_now.strftime("%Y-%m-%d")
    time_str = ist_now.strftime("%H:%M")
    updated_str = ist_now.strftime("%Y-%m-%d %H:%M IST")
    month_key = ist_now.strftime("%Y-%m")

    journal = load_journal()
    trades = journal["trades"]
    bucket = ensure_funnel_month(journal, month_key)
    added = 0

    for item, live_price in triggered_items:
        symbol = item.get("symbol", "Unknown")
        tv_symbol = item.get("tv_symbol", "")
        item_type = item.get("item_type", "STOCK")
        target = round(float(item.get("target", 0) or 0), 2)
        entry_price = round(float(live_price), 2)

        if tv_symbol:
            bo_key = "stock_breakouts" if item_type == "STOCK" else "sector_breakouts"
            sq_key = "stock_squeezes" if item_type == "STOCK" else "sector_squeezes"
            if tv_symbol not in bucket[bo_key]:
                bucket[bo_key].append(tv_symbol)
            if tv_symbol not in bucket[sq_key]:
                bucket[sq_key].append(tv_symbol)

        already_logged = any(
            t.get("tv_symbol") == tv_symbol and t.get("breakout_date") == today_str
            for t in trades
        )
        if already_logged:
            continue

        sl_pct = SECTOR_INITIAL_SL_PCT if item_type == "SECTOR" else STOCK_INITIAL_SL_PCT
        initial_stop = round(entry_price * (1.0 - sl_pct / 100.0), 2)
        formatted_symbol = tv_symbol.replace(":", "%3A")
        tv_link = f"https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval=1W" if tv_symbol else ""

        is_stock = (item_type == "STOCK")
        rev_cr = to_crores_or_none(item.get("total_revenue")) if is_stock else None
        ni_cr = to_crores_or_none(item.get("net_income")) if is_stock else None
        ebitda_cr = to_crores_or_none(item.get("ebitda")) if is_stock else None
        eps_val = round_or_none(item.get("eps")) if is_stock else None

        trade_entry = {
            "trade_id": f"BO-{ist_now.strftime('%Y%m%d')}-{symbol}",
            "breakout_date": today_str,
            "breakout_time_ist": time_str,
            "symbol": symbol,
            "tv_symbol": tv_symbol,
            "yf_symbol": item.get("yf_symbol") if is_stock else None,
            "item_type": item_type,
            "breakout_price": target,
            "trigger_price": entry_price,
            "lh_date": item.get("lh_date", ""),
            "age_years": round(float(item.get("age_years", 0) or 0), 2),
            "total_revenue_cr": rev_cr,
            "net_income_cr": ni_cr,
            "ebitda_cr": ebitda_cr,
            "eps": eps_val,
            "current_price": entry_price,
            "current_pct": 0.0,
            "ret_1w_pct": None,
            "ret_1m_pct": None,
            "ret_3m_pct": None,
            "ret_6m_pct": None,
            "peak_price": entry_price,
            "trough_price": entry_price,
            "mfe_pct": 0.0,
            "mfe_date": today_str,
            "mae_pct": 0.0,
            "mae_date": today_str,
            "post_exit_high_price": entry_price,
            "true_6m_peak_pct": 0.0,
            "true_6m_peak_date": today_str,
            "initial_stop_pct": sl_pct,
            "initial_stop": initial_stop,
            "active_stop": initial_stop,
            "breakeven_armed": False,
            "hit_2r": False,
            "status": "OPEN",
            "exit_date": None,
            "exit_price": None,
            "exit_reason": None,
            "realized_pct": None,
            "r_multiple": None,
            "days_held": 0,
            "sessions_tracked": 0,
            "last_bar_date": "",
            "tracking_complete": False,
            "tv_link": tv_link
        }
        trades.append(trade_entry)
        added += 1

    if added > 0:
        journal["meta"]["last_updated"] = updated_str
        journal["meta"]["live_price_updated_ist"] = updated_str
        save_journal(journal)
        print(f"[+] Logged {added} confirmed live breakout(s) to {JOURNAL_FILE}.")

    # Always sync remaining_items to Squeeze_Radar so triggered symbols drop off immediately
    history = load_alert_history()
    squeeze_rows = build_squeeze_radar_rows(remaining_items, history, updated_str)
    sync_journal_to_gsheet(journal, squeeze_radar=squeeze_rows)

def update_open_journal_prices(tv=None, skip_tv_symbols=None):
    """
    Safely updates ONLY current_price and current_pct for active OPEN trades in journal.json.
    Never modifies last_bar_date, days_held, sessions_tracked, active_stop, status, or exit fields
    so test.py's official EOD Daily-Close stop-loss and trailing engine remains unaffected.
    """
    if not os.path.exists(JOURNAL_FILE):
        return

    journal = load_journal()
    trades = journal.get("trades", [])
    skip_set = set(skip_tv_symbols or [])
    open_trades = [
        t for t in trades
        if t.get("status") == "OPEN" and t.get("tv_symbol") not in skip_set
    ]
    if not open_trades:
        return

    if tv is None and any(t.get("item_type") == "SECTOR" for t in open_trades):
        try:
            tv = TvDatafeed()
        except Exception as e:
            print(f"[-] Failed to initialize TradingView feed for open journal sectors: {e}")

    changed = False
    refreshed_count = 0

    for trade in open_trades:
        symbol = trade.get("symbol", "Unknown")
        item_type = trade.get("item_type", "STOCK")
        entry_price = float(trade.get("trigger_price") or trade.get("breakout_price") or 0)
        if entry_price <= 0:
            continue

        live_price = None
        try:
            if item_type == "SECTOR":
                live_price = get_live_sector_price(tv, trade.get("tv_symbol", ""))
            else:
                yf_sym = resolve_yf_symbol(symbol, trade.get("yf_symbol"), trade.get("tv_symbol"))
                live_price = get_live_stock_price(yf_sym)
        except Exception as e:
            print(f"[-] Error fetching live price for open trade {symbol}: {e}")
            continue

        if live_price is None:
            print(f"[-] Could not fetch live price for open trade {symbol}")
            continue

        new_price = round(live_price, 2)
        new_pct = round(((new_price - entry_price) / entry_price) * 100.0, 2)
        old_price = trade.get("current_price")
        old_pct = trade.get("current_pct")

        print(f"Refreshing OPEN {item_type} {symbol} -> LTP: {new_price:.2f} ({new_pct:+.2f}%)")

        if new_price != old_price or new_pct != old_pct:
            trade["current_price"] = new_price
            trade["current_pct"] = new_pct
            changed = True
            refreshed_count += 1

    if changed:
        ist_now = datetime.now(tz=IST)
        updated_str = ist_now.strftime("%Y-%m-%d %H:%M IST")
        journal["meta"]["last_updated"] = updated_str
        journal["meta"]["live_price_updated_ist"] = updated_str
        save_journal(journal)
        print(f"[+] Updated live intraday price for {refreshed_count} active OPEN trade(s) in {JOURNAL_FILE}.")
    else:
        print("[*] Active OPEN trade prices unchanged. Skipping journal.json rewrite.")

# ==============================================================================
# PLAYWRIGHT VISUAL ENGINE (MATCHES test.py)
# ==============================================================================
def automate_tv_login(page):
    if not TV_USERNAME or not TV_PASSWORD:
        return

    print("🔑 Attempting live TradingView login via human-emulation...")
    try:
        page.goto("https://www.tradingview.com/", timeout=60000)
        page.wait_for_timeout(4000)

        page.locator('.tv-header__user-menu-button--anonymous').click(timeout=10000)
        page.wait_for_timeout(1500)

        page.locator('button[data-name="header-user-menu-sign-in"]').click(timeout=10000)
        page.wait_for_timeout(3000)

        try:
            page.locator('span:has-text("Email")').first.click(timeout=5000)
            page.wait_for_timeout(2000)
        except Exception:
            pass

        user_input = page.locator('input[name="id_username"]')
        user_input.click()
        page.wait_for_timeout(400)
        user_input.press_sequentially(TV_USERNAME, delay=120)
        page.wait_for_timeout(800)

        pass_input = page.locator('input[name="id_password"]')
        pass_input.click()
        page.wait_for_timeout(400)
        pass_input.press_sequentially(TV_PASSWORD, delay=120)
        page.wait_for_timeout(1000)

        pass_input.press("Enter")
        page.wait_for_timeout(12000)
        print("✅ Login sequence completed.")
    except Exception as e:
        error_details = traceback.format_exc()
        print(f"⚠️ Login sequence failed: {e}")
        send_error_to_discord(error_details, context="Watchdog TV Login")

def capture_breakout_chart(page, tv_symbol, timeframe="1W"):
    print(f"📸 Generating weekly chart snapshot for {tv_symbol}...")
    formatted_symbol = tv_symbol.replace(":", "%3A")
    url = f"https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval={timeframe}&theme=light"
    screenshot_path = f"{tv_symbol.replace(':', '_')}_breakout.png"

    page.goto(url, timeout=60000)
    page.wait_for_timeout(6000)

    for selector in ['button[aria-label="Close dialog"]', 'button:has-text("Accept all")', 'button[aria-label="Close"]']:
        try:
            page.locator(selector).click(timeout=1500)
        except Exception:
            pass

    try:
        page.get_by_text("5Y", exact=True).click(timeout=3000)
        page.wait_for_timeout(1500)
        page.keyboard.type("1W", delay=100)
        page.keyboard.press("Enter")
        page.wait_for_timeout(2500)
        for _ in range(2):
            page.keyboard.press("Control+ArrowDown")
            page.wait_for_timeout(200)
        for _ in range(3):
            page.keyboard.press("ArrowLeft")
            page.wait_for_timeout(100)
    except Exception:
        for _ in range(4):
            page.keyboard.press("Control+ArrowDown")
            page.wait_for_timeout(150)

    page.mouse.click(720, 405)
    page.wait_for_timeout(1000)
    native_success = False

    try:
        with page.expect_download(timeout=6000) as download_info:
            page.keyboard.down("Control")
            page.keyboard.down("Alt")
            page.keyboard.press("s")
            page.keyboard.up("Alt")
            page.keyboard.up("Control")

        download_info.value.save_as(screenshot_path)
        native_success = True
    except Exception:
        pass

    if not native_success:
        try:
            camera_btn = page.locator('button[id="header-toolbar-screenshot"], [data-name="header-toolbar-screenshot"]').first
            camera_btn.click(timeout=5000)
            page.wait_for_selector('[data-name="save-chart-image"]', state="visible", timeout=3000)

            with page.expect_download(timeout=6000) as download_info:
                page.locator('[data-name="save-chart-image"]').click()

            download_info.value.save_as(screenshot_path)
            native_success = True
        except Exception:
            pass

    if not native_success:
        try:
            page.evaluate('''
                const leftBar = document.querySelector('[class*="layout__area--left"]'); if (leftBar) leftBar.style.display = 'none';
                const topBar = document.querySelector('[class*="layout__area--top"]'); if (topBar) topBar.style.display = 'none';
                const rightBar = document.querySelector('[class*="layout__area--right"]'); if (rightBar) rightBar.style.display = 'none';
                const bottomWidget = document.querySelector('[data-name="bottom-widget-bar"]'); if (bottomWidget) bottomWidget.style.display = 'none';
            ''')
            page.wait_for_timeout(800)
        except Exception:
            pass
        page.screenshot(path=screenshot_path)

    return screenshot_path

# ==============================================================================
# DISCORD ALERT DELIVERY
# ==============================================================================
def send_alert(item, live_price, image_path=None):
    target_webhook = DISCORD_STOCK_WEBHOOK if item["item_type"] == "STOCK" else DISCORD_SECTOR_WEBHOOK

    if not target_webhook:
        print(f"[-] Webhook missing for {item['item_type']}")
        return

    symbol = item["symbol"]
    target = float(item["target"])
    tv_symbol = item.get("tv_symbol", "")

    formatted_symbol = tv_symbol.replace(":", "%3A")
    tv_link = f"<https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval=1W>"

    if item["item_type"] == "SECTOR":
        title = f"🚀 **LIVE SECTOR BREAKOUT TRIGGERED: {symbol}**"
        body = (
            f"• Current Level: {live_price:.2f}\n"
            f"• Breakout Target (Absolute Ceiling): {target:.2f}\n"
            f"• Status: Active Intraday Breakout\n"
        )
    else:
        sector_name = str(item.get("sector") or "").strip()
        sector_badge = f" `[{sector_name}]`" if sector_name else ""
        title = f"🚨 **LIVE STOCK BREAKOUT TRIGGERED: {symbol}**{sector_badge}"
        body = (
            f"• Current Price: ₹{live_price:.2f}\n"
            f"• Breakout Target (Lifetime High): ₹{target:.2f}\n"
            f"• Status: Active Intraday Breakout\n"
        )

    content_text = (
        f"{title}\n\n"
        f"**TECHNICAL**\n{body}\n"
        f"**CHART**\n*Attached: Weekly (1W) timeframe chart.*\n\n"
        f"📊 **Interactive Chart:** {tv_link}"
    )

    try:
        if image_path and os.path.exists(image_path):
            with open(image_path, "rb") as f:
                files = {"file": (os.path.basename(image_path), f, "image/png")}
                res = requests.post(target_webhook, data={"content": content_text}, files=files, timeout=25)
        else:
            res = requests.post(target_webhook, json={"content": content_text}, timeout=10)

        if res.status_code in [200, 204]:
            print(f"[+] Alert sent for {symbol}")
        else:
            send_error_to_discord(f"Webhook returned status {res.status_code}: {res.text}", context=f"Alert Delivery ({symbol})")
    except Exception as e:
        print(f"[-] Alert failed for {symbol}: {e}")
        send_error_to_discord(traceback.format_exc(), context=f"Alert Delivery ({symbol})")
    finally:
        if image_path and os.path.exists(image_path):
            os.remove(image_path)

# ==============================================================================
# LIVE PRICE CHECKER
# ==============================================================================
def resolve_yf_symbol(symbol, yf_symbol=None, tv_symbol=None):
    if yf_symbol:
        return yf_symbol
    base = tv_symbol.split(":")[-1].strip() if (tv_symbol and ":" in tv_symbol) else str(symbol or "").strip()
    return f"{base.replace('_', '-')}.NS"

def get_live_stock_price(yf_symbol):
    tk = yf.Ticker(yf_symbol)
    try:
        price = float(tk.fast_info["lastPrice"])
        if math.isfinite(price) and price > 0:
            return price
    except Exception:
        pass
    try:
        df = tk.history(period="1d", auto_adjust=False)
        if df is not None and not df.empty:
            price = float(df["Close"].iloc[-1])
            if math.isfinite(price) and price > 0:
                return price
    except Exception:
        pass
    return None

def get_live_sector_price(tv, tv_symbol):
    if not tv or ":" not in tv_symbol:
        return None
    try:
        exchange, symbol = tv_symbol.split(":", 1)
        df = tv.get_hist(symbol=symbol, exchange=exchange, interval=Interval.in_daily, n_bars=2)
        if df is not None and not df.empty:
            price = float(df["close"].iloc[-1])
            if math.isfinite(price) and price > 0:
                return price
    except Exception:
        pass
    return None

def main():
    watchlist = []
    if not os.path.exists(WATCHLIST_FILE):
        print("No watchlist.json found. Skipping watchlist check.")
    else:
        try:
            with open(WATCHLIST_FILE, "r") as f:
                loaded = json.load(f)
                watchlist = loaded if isinstance(loaded, list) else []
        except Exception as e:
            err_msg = traceback.format_exc()
            print(f"Error reading watchlist: {e}")
            send_error_to_discord(err_msg, context="Reading watchlist.json")

    tv = None
    if any(item.get("item_type") == "SECTOR" for item in watchlist):
        try:
            tv = TvDatafeed()
        except Exception as e:
            print(f"[-] Failed to initialize TradingView feed in Watchdog: {e}")

    triggered_items = []
    remaining_items = []

    if watchlist:
        for item in watchlist:
            symbol = item.get("symbol", "Unknown")
            target = float(item.get("target", 0))
            live_price = None

            try:
                if item.get("item_type") == "SECTOR":
                    live_price = get_live_sector_price(tv, item.get("tv_symbol", ""))
                else:
                    yf_symbol = resolve_yf_symbol(symbol, item.get("yf_symbol"), item.get("tv_symbol"))
                    live_price = get_live_stock_price(yf_symbol)

                if live_price is not None:
                    print(f"Checking {item.get('item_type', 'STOCK')} {symbol} -> LTP: {live_price:.2f} | Target: {target:.2f}")

                    if live_price >= target and target > 0:
                        triggered_items.append((item, live_price))
                    else:
                        if target > 0:
                            item["current_price"] = round(live_price, 2)
                            item["distance_pct"] = round(max(0.0, ((target - live_price) / target) * 100.0), 2)
                        remaining_items.append(item)
                else:
                    print(f"[-] Could not fetch live price for {symbol}")
                    remaining_items.append(item)

            except Exception as e:
                print(f"Error checking {symbol}: {e}")
                remaining_items.append(item)
    else:
        print("Watchlist is empty. Skipping breakout checks.")

    if triggered_items:
        print(f"\n[!] Initializing Visual Engine for {len(triggered_items)} live breakout(s)...")
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
            context = browser.new_context(
                viewport={"width": 1440, "height": 810},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                accept_downloads=True
            )
            page = context.new_page()

            automate_tv_login(page)

            for item, live_price in triggered_items:
                screenshot_path = None
                try:
                    screenshot_path = capture_breakout_chart(page, item["tv_symbol"], timeframe="1W")
                except Exception as e:
                    error_trace = traceback.format_exc()
                    print(f"[-] Failed to capture chart for {item['symbol']}: {e}")
                    send_error_to_discord(error_trace, context=f"Watchdog Chart Snapshot ({item['symbol']})")

                send_alert(item, live_price, screenshot_path)

            browser.close()

        clear_from_alert_history([item.get("tv_symbol") for item, _ in triggered_items if item.get("tv_symbol")])

    # Only rewrite watchlist.json when a breakout actually triggers
    if triggered_items:
        try:
            with open(WATCHLIST_FILE, "w") as f:
                json.dump(remaining_items, f, indent=4)
        except Exception:
            send_error_to_discord(traceback.format_exc(), context="Saving watchlist.json")

        if ENABLE_JOURNAL_ENGINE:
            log_breakouts_to_journal(triggered_items, remaining_items)
    elif watchlist:
        print("[*] No breakouts triggered. Skipping watchlist.json rewrite.")

    # Refresh live current_price & current_pct for active OPEN trades in journal.json
    if ENABLE_JOURNAL_ENGINE and ENABLE_LIVE_JOURNAL_PRICES:
        try:
            newly_triggered_syms = [
                item.get("tv_symbol") for item, _ in triggered_items if item.get("tv_symbol")
            ]
            update_open_journal_prices(tv=tv, skip_tv_symbols=newly_triggered_syms)
        except Exception:
            send_error_to_discord(traceback.format_exc(), context="Watchdog Live Open Journal Price Refresh")

if __name__ == "__main__":
    try:
        if ENABLE_HOLIDAY_INTERCEPTOR:
            today_str = datetime.now(tz=IST).strftime("%Y-%m-%d")
            status = get_indian_market_status(today_str)

            if status["is_weekend"]:
                print(f"Today ({today_str}) is a weekend. Exiting silently.")
                sys.exit(0)

            if not status["is_open"]:
                print(f"Indian Market Holiday Detected ({today_str}): {status['reason']}. Exiting silently.")
                sys.exit(0)

        main()
    except SystemExit:
        raise
    except Exception:
        crit_err = traceback.format_exc()
        print("CRITICAL WATCHDOG CRASH:\n", crit_err)
        send_error_to_discord(crit_err, context="Watchdog Main Execution")
        sys.exit(1)
