"""
UNIFIED BREAKOUT SCANNER (STOCKS & SECTORS) + HYBRID DISCORD ALERTS + JOURNAL ENGINE
==================================================================================
1. Stocks: Multi-Year Breakout (2Y+ Age, <= 5% Gap, Verified Aligned TTM Fundamentals).
2. Sectors: 1-10Y Squeezes (Mon-Fri, <= 5% Gap) + Tight Friday ATH Scan (< 1% Gap).
3. Hybrid Alerting:
  - Day 1 (New Entry): Full TTM Fundamentals + Crisp Native Playwright Weekly Chart.
  - Day 2+ / Re-entry: Compact Daily Squeeze Radar (text-only, closest to ATH first).
  - Friday Fresh ATH: Compact text list posted first (info-only).
  - Friday Near ATH (< 1%): Full Native Weekly Charts posted second for visual
    price-action review (info-only, NEVER added to watchlist.json or alert_history.json).
4. Performance Journal, Squeeze Radar Tab & Monthly Scorecard:
- Updates confirmed live breakouts in journal.json every evening (Option B trailing
    engine + 6-month / 120-session post-exit peak & horizon observer).
- Tracks monthly Squeeze-to-Breakout conversion ratio.
- Syncs Breakout_Journal, Monthly_Scorecard, and active <= 5% Squeeze_Radar
    to Google Sheets (via GSHEET_WEBHOOK_URL).
- Posts separate Monthly Strategy Scorecards to existing Stock & Sector Discord
    webhooks on the last calendar day of every month (even on weekends/holidays),
    or standalone via GitHub Actions dropdown (RUN_MODE).
5. Holiday Shield: Silent exit on weekends & Indian market holidays (XBOM calendar),
   except posting the Month-End Scorecards when month-end falls on a closed day.
6. Optimization: Playwright launches ONCE only when Day 1 or Friday Near-ATH charts exist.
7. Error Shield: Universal Bug Reporter routed to DISCORD_BUG_WEBHOOK with run link.
8. Execution: Silent exit on 0-candidate days (no Discord spam).
"""

import os
import time
import sys
import json
import warnings
import traceback
from io import StringIO
import requests
from datetime import datetime, timedelta, timezone
import pandas as pd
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
# HYBRID RADAR & HOLIDAY SETTINGS (EASY TOGGLES)
# ==============================================================================
WATCHLIST_FILE = "watchlist.json"
ALERT_HISTORY_FILE = "alert_history.json"
JOURNAL_FILE = "journal.json"
CLICKABLE_RADAR_LINKS = True          # True: ticker name opens TradingView | False: pure plain text
ALERT_RESET_DAYS = 90                 # Fresh Day 1 chart after 90 days; set to None for permanent text-only until breakout
ENABLE_FRIDAY_MOMENTUM = True         # True: Friday Fresh/Near ATH scan (never arms watchdog) | False: disable completely
ENABLE_FRIDAY_NEAR_ATH_CHARTS = True  # True: attach native weekly charts for Friday Near ATH (< 1%) | False: compact text
FRIDAY_MOMENTUM_MAX_GAP_PCT = 1.0     # Strict < 1.0% cutoff for Friday Fresh/Near ATH sector scan
ENABLE_HOLIDAY_INTERCEPTOR = True     # True: exit silently on weekends & NSE/BSE holidays | False: bypass for manual testing
EXTRA_NSE_HOLIDAYS = set()            # Optional ad-hoc closures in "YYYY-MM-DD" format, e.g. {"2026-01-15"}
USD_TO_INR_RATE = float(os.environ.get("USD_TO_INR_RATE", "84.0"))

# ==============================================================================
# JOURNAL & MECHANICAL EXIT RULES (OPTION B — EASY TO TUNE AFTER DATA BUILDS)
# ==============================================================================
ENABLE_JOURNAL_ENGINE = True
ENABLE_MONTHLY_SCORECARD = True

# Stocks: -8% initial SL (Daily Close) -> Breakeven at +16% (2R) -> 12% peak trail
STOCK_INITIAL_SL_PCT = 8.0
STOCK_BE_TRIGGER_PCT = 16.0
STOCK_TRAIL_PCT = 12.0

# Sectors: tighter -4% initial SL (Daily Close) -> Breakeven at +8% (2R) -> 6% peak trail
SECTOR_INITIAL_SL_PCT = 4.0
SECTOR_BE_TRIGGER_PCT = 8.0
SECTOR_TRAIL_PCT = 6.0

BREAKEVEN_BAND_PCT = 0.25             # Realized returns within +/-0.25% count as BREAKEVEN
POST_EXIT_OBSERVE_SESSIONS = 120      # Continue tracking peak & horizon returns for 6 months (120 trading sessions)

# ==============================================================================
# SECURE DISCORD WEBHOOK & AUTH CONFIGURATION
# ==============================================================================
DISCORD_STOCK_WEBHOOK = os.environ.get("DISCORD_WEBHOOK")
DISCORD_SECTOR_WEBHOOK = os.environ.get("DISCORD_SECTOR_WEBHOOK")
DISCORD_BUG_WEBHOOK = os.environ.get("DISCORD_BUG_WEBHOOK")
GSHEET_WEBHOOK_URL = os.environ.get("GSHEET_WEBHOOK_URL", "").strip()
TV_USERNAME = os.environ.get("TV_USERNAME")
TV_PASSWORD = os.environ.get("TV_PASSWORD")
RUN_MODE = os.environ.get("RUN_MODE", "Normal Evening Scan").strip()

# ==============================================================================
# NSE & TRADINGVIEW SECTOR BADGE MAPPING
# ==============================================================================
NSE_INDUSTRY_MAP = {
    "automobile and auto components": "Auto",
    "capital goods": "Cap Goods",
    "chemicals": "Chemicals",
    "construction": "Infra",
    "construction materials": "Cement",
    "consumer durables": "Cons Durables",
    "consumer services": "Cons Services",
    "diversified": "Diversified",
    "fast moving consumer goods": "FMCG",
    "financial services": "Finance",
    "forest materials": "Forest",
    "healthcare": "Pharma",
    "information technology": "IT",
    "media entertainment & publication": "Media",
    "metals & mining": "Metals",
    "oil gas & consumable fuels": "Oil & Gas",
    "power": "Power",
    "realty": "Realty",
    "services": "Services",
    "telecommunication": "Telecom",
    "textiles": "Textiles",
    "utilities": "Utilities"
}

TV_SECTOR_MAP = {
    "finance": "Finance",
    "health technology": "Pharma",
    "health services": "Pharma",
    "technology services": "IT",
    "electronic technology": "Cap Goods",
    "producer manufacturing": "Cap Goods",
    "consumer non-durables": "FMCG",
    "consumer durables": "Cons Durables",
    "consumer services": "Cons Services",
    "process industries": "Chemicals",
    "non-energy minerals": "Metals",
    "energy minerals": "Oil & Gas",
    "utilities": "Power",
    "industrial services": "Infra",
    "commercial services": "Services",
    "transportation": "Services",
    "distribution services": "Services",
    "communications": "Telecom",
    "retail trade": "Retail",
    "miscellaneous": "Diversified"
}

def fetch_nse_sector_map():
    urls = [
        "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
        "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/csv,text/plain,*/*"
    }
    for url in urls:
        try:
            res = requests.get(url, headers=headers, timeout=10)
            if res.status_code == 200 and "Symbol" in res.text:
                df = pd.read_csv(StringIO(res.text))
                cols = {c.strip().lower(): c for c in df.columns}
                sym_col = cols.get("symbol")
                ind_col = cols.get("industry")
                if sym_col and ind_col:
                    sector_map = {}
                    for _, row in df.iterrows():
                        sym = str(row[sym_col]).strip().upper()
                        ind = str(row[ind_col]).strip()
                        if sym and ind and ind.lower() != "nan":
                            sector_map[sym] = ind
                    if sector_map:
                        print(f"[+] Loaded NSE sector mapping for {len(sector_map)} stocks.")
                        return sector_map
        except Exception:
            continue
    print("[*] NSE CSV unavailable; using TradingView sector/industry fallback.")
    return {}

def resolve_stock_sector(symbol, tv_sector, tv_industry, nse_sector_map):
    sym_key = str(symbol or "").strip().upper()
    nse_ind = nse_sector_map.get(sym_key)
    if nse_ind:
        return NSE_INDUSTRY_MAP.get(nse_ind.lower(), nse_ind)

    ind_low = str(tv_industry or "").strip().lower()
    sec_raw = str(tv_sector or "").strip()
    sec_low = sec_raw.lower()

    if any(k in ind_low for k in ("pharma", "hospital", "medical", "health", "biotech")):
        return "Pharma"
    if any(k in ind_low for k in ("auto", "motor vehicle", "truck", "tire", "tyre")):
        return "Auto"
    if any(k in ind_low for k in ("software", "information technology", "it service", "internet")):
        return "IT"
    if any(k in ind_low for k in ("chemical", "fertiliz", "agrochem")):
        return "Chemicals"
    if any(k in ind_low for k in ("cement", "construction material")):
        return "Cement"
    if any(k in ind_low for k in ("aerospace", "defense", "defence")):
        return "Defence"
    if any(k in ind_low for k in ("bank", "financ", "insurance", "broking", "investment")):
        return "Finance"
    if any(k in ind_low for k in ("steel", "metal", "mining", "aluminum", "copper")):
        return "Metals"
    if any(k in ind_low for k in ("oil", "gas", "petroleum", "refin", "coal")):
        return "Oil & Gas"
    if any(k in ind_low for k in ("power", "electric util", "renewable")):
        return "Power"
    if any(k in ind_low for k in ("real estate", "reit")):
        return "Realty"
    if any(k in ind_low for k in ("telecom", "wireless")):
        return "Telecom"
    if any(k in ind_low for k in ("textile", "apparel", "footwear")):
        return "Textiles"
    if any(k in ind_low for k in ("media", "broadcast", "publishing", "entertain")):
        return "Media"
    if any(k in ind_low for k in ("engineering", "construction")):
        return "Infra"

    if sec_low in TV_SECTOR_MAP:
        return TV_SECTOR_MAP[sec_low]
    return sec_raw

# ==============================================================================
# 🚨 DISCORD UNIVERSAL ERROR REPORTER
# ==============================================================================
def send_error_to_discord(error_msg, context=""):
    if not DISCORD_BUG_WEBHOOK:
        print(f"[-] DISCORD_BUG_WEBHOOK not configured. Suppressing bug report for: {context}")
        return

    tag = f"🚨 [{PROJECT_NAME} Error]"
    if context:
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

# ==============================================================================
# FUNDAMENTAL HELPERS (TTM CURRENCY & NULL HANDLING)
# ==============================================================================
def to_inr_value(val, is_usd=False):
    if val is None or val == -1:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num * USD_TO_INR_RATE if is_usd else num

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

def format_crores(val):
    if val is None:
        return "N/A"
    return f"₹{float(val) / 10_000_000.0:,.2f} Cr"

def format_eps(val):
    if val is None:
        return "N/A"
    return f"₹{float(val):,.2f}"

# ==============================================================================
# 📅 INDIAN STOCK MARKET HOLIDAY INTERCEPTOR & MONTH-END CHECK
# ==============================================================================
def is_last_day_of_month(date_obj):
    return (date_obj + timedelta(days=1)).day == 1

def get_indian_market_status(date_str):
    date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
    if date_obj.weekday() >= 5:
        return {"is_weekend": True, "is_open": False, "reason": "Weekend"}

    if date_str in EXTRA_NSE_HOLIDAYS:
        return {"is_weekend": False, "is_open": False, "reason": "a custom NSE holiday override"}

    if xcals is None:
        msg = "Missing dependency: 'exchange-calendars' is not installed. Skipping holiday check."
        print(f"⚠️ {msg}")
        send_error_to_discord(msg, context="Holiday Interceptor")
        return {"is_weekend": False, "is_open": True, "reason": None}

    try:
        in_cal = xcals.get_calendar("XBOM")
        in_open = bool(in_cal.is_session(date_str))
    except Exception:
        send_error_to_discord(traceback.format_exc(), context="Holiday Interceptor (XBOM)")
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
# ALERT HISTORY & WATCHLIST MEMORY MANAGEMENT
# ==============================================================================
def load_alert_history():
    if not os.path.exists(ALERT_HISTORY_FILE):
        return {}
    try:
        with open(ALERT_HISTORY_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"[-] Failed to read {ALERT_HISTORY_FILE}: {e}")
        send_error_to_discord(traceback.format_exc(), context="Reading alert_history.json")
        return {}

def save_alert_history(history):
    try:
        with open(ALERT_HISTORY_FILE, "w") as f:
            json.dump(history, f, indent=4)
        print(f"[+] Saved {len(history)} tracked record(s) to {ALERT_HISTORY_FILE}.")
    except Exception as e:
        print(f"[-] Failed to write {ALERT_HISTORY_FILE}: {e}")
        send_error_to_discord(traceback.format_exc(), context="Saving alert_history.json")

def load_watchlist():
    if not os.path.exists(WATCHLIST_FILE):
        return []
    try:
        with open(WATCHLIST_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception as e:
        print(f"[-] Failed to read {WATCHLIST_FILE}: {e}")
        send_error_to_discord(traceback.format_exc(), context="Reading watchlist.json")
        return []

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
# 📒 BREAKOUT PERFORMANCE JOURNAL, GOOGLE SHEETS SYNC & MONTHLY SCORECARD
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
        send_error_to_discord(traceback.format_exc(), context="Reading journal.json")
        return empty_journal()

def save_journal(journal):
    try:
        with open(JOURNAL_FILE, "w") as f:
            json.dump(journal, f, indent=4)
        print(f"[+] Saved {len(journal.get('trades', []))} breakout trade(s) to {JOURNAL_FILE}.")
    except Exception as e:
        print(f"[-] Failed to write {JOURNAL_FILE}: {e}")
        send_error_to_discord(traceback.format_exc(), context="Saving journal.json")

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

def record_monthly_squeezes(journal, qualified_items, month_key):
    bucket = ensure_funnel_month(journal, month_key)
    for q in qualified_items:
        # Strict safeguard: exclude Friday <1% momentum sectors from multi-year squeeze funnel
        if q.get("alert_type") == "MOMENTUM":
            continue
        tv_sym = q.get("tv_symbol")
        if not tv_sym:
            continue
        key = "stock_squeezes" if q.get("item_type") == "STOCK" else "sector_squeezes"
        if tv_sym not in bucket[key]:
            bucket[key].append(tv_sym)

def get_rule_params(item_type):
    if item_type == "SECTOR":
        return SECTOR_INITIAL_SL_PCT, SECTOR_BE_TRIGGER_PCT, SECTOR_TRAIL_PCT
    return STOCK_INITIAL_SL_PCT, STOCK_BE_TRIGGER_PCT, STOCK_TRAIL_PCT

def fetch_trade_history_df(trade, tv_client):
    item_type = trade.get("item_type", "STOCK")
    try:
        if item_type == "SECTOR":
            tv_sym = trade.get("tv_symbol", "")
            if not tv_client or ":" not in tv_sym:
                return None
            exchange, symbol = tv_sym.split(":", 1)
            df = tv_client.get_hist(symbol=symbol, exchange=exchange, interval=Interval.in_daily, n_bars=260)
            if df is None or df.empty:
                return None
            df = df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close"})
            return df
        else:
            yf_sym = trade.get("yf_symbol") or tv_to_yf(trade.get("tv_symbol", ""))
            tk = yf.Ticker(yf_sym)
            df = tk.history(period="1y", auto_adjust=False)
            if df is None or df.empty:
                return None
            return df
    except Exception as e:
        print(f"[-] Journal data error for {trade.get('symbol')}: {e}")
        return None

def update_journal_trades(journal, tv_client, ist_now):
    trades = journal.get("trades", [])
    if not trades:
        return

    updated_count = 0
    cutoff_time = datetime.strptime("15:30", "%H:%M").time()

    for trade in trades:
        if trade.get("tracking_complete"):
            continue

        breakout_date_str = trade.get("breakout_date")
        entry_price = float(trade.get("trigger_price") or trade.get("breakout_price") or 0)
        if not breakout_date_str or entry_price <= 0:
            continue

        df = fetch_trade_history_df(trade, tv_client)
        if df is None or df.empty:
            continue

        # Drop incomplete intraday candle if test.py is manually triggered before 3:30 PM IST
        if df.index[-1].date() == ist_now.date() and ist_now.time() < cutoff_time:
            df = df.iloc[:-1]
        if df.empty:
            continue

        sl_pct, be_trigger_pct, trail_pct = get_rule_params(trade.get("item_type", "STOCK"))
        last_bar_date = trade.get("last_bar_date") or ""
        breakout_dt = datetime.strptime(breakout_date_str, "%Y-%m-%d").date()

        trade.setdefault("initial_stop", round(entry_price * (1.0 - sl_pct / 100.0), 2))
        trade.setdefault("active_stop", trade["initial_stop"])
        trade.setdefault("peak_price", entry_price)
        trade.setdefault("trough_price", entry_price)
        trade.setdefault("post_exit_high_price", entry_price)
        trade.setdefault("mfe_pct", 0.0)
        trade.setdefault("mae_pct", 0.0)
        trade.setdefault("true_6m_peak_pct", 0.0)
        trade.setdefault("breakeven_armed", False)
        trade.setdefault("hit_2r", False)
        trade.setdefault("days_held", 0)
        trade.setdefault("sessions_tracked", 0)

        trade_touched = False

        for idx, row in df.iterrows():
            bar_dt = idx.date()
            if bar_dt < breakout_dt:
                continue
            bar_str = bar_dt.strftime("%Y-%m-%d")
            if last_bar_date and bar_str <= last_bar_date:
                continue

            high_p = float(row["High"])
            low_p = float(row["Low"])
            close_p = float(row["Close"])
            close_ret = round(((close_p - entry_price) / entry_price) * 100.0, 2)
            is_after_breakout_day = (bar_dt > breakout_dt)

            if is_after_breakout_day:
                trade["sessions_tracked"] = int(trade.get("sessions_tracked", 0)) + 1

            sessions = int(trade.get("sessions_tracked", 0))
            trade["current_price"] = round(close_p, 2)
            trade["current_pct"] = close_ret

            # Layer 2: Post-Exit Observer (strictly tracks 6M / 120 trading sessions)
            if sessions <= POST_EXIT_OBSERVE_SESSIONS:
                if high_p > float(trade.get("post_exit_high_price", entry_price)):
                    trade["post_exit_high_price"] = round(high_p, 2)
                    trade["true_6m_peak_pct"] = round(((high_p - entry_price) / entry_price) * 100.0, 2)
                    trade["true_6m_peak_date"] = bar_str

                if sessions == 5 and trade.get("ret_1w_pct") is None:
                    trade["ret_1w_pct"] = close_ret
                elif sessions == 20 and trade.get("ret_1m_pct") is None:
                    trade["ret_1m_pct"] = close_ret
                elif sessions == 60 and trade.get("ret_3m_pct") is None:
                    trade["ret_3m_pct"] = close_ret
                elif sessions == 120 and trade.get("ret_6m_pct") is None:
                    trade["ret_6m_pct"] = close_ret

            # Layer 1: Mechanical Trade Engine (Option B — Daily Close stop check, zero same-bar lookahead)
            if trade.get("status") == "OPEN":
                if is_after_breakout_day:
                    trade["days_held"] = int(trade.get("days_held", 0)) + 1

                if high_p > float(trade.get("peak_price", entry_price)):
                    trade["peak_price"] = round(high_p, 2)
                    trade["mfe_pct"] = round(((high_p - entry_price) / entry_price) * 100.0, 2)
                    trade["mfe_date"] = bar_str

                if low_p < float(trade.get("trough_price", entry_price)):
                    trade["trough_price"] = round(low_p, 2)
                    trade["mae_pct"] = round(((low_p - entry_price) / entry_price) * 100.0, 2)
                    trade["mae_date"] = bar_str

                active_stop = float(trade.get("active_stop", trade["initial_stop"]))
                if close_p <= active_stop:
                    trade["exit_date"] = bar_str
                    trade["exit_price"] = round(close_p, 2)
                    trade["realized_pct"] = close_ret
                    trade["r_multiple"] = round(close_ret / sl_pct, 2)

                    if close_ret > BREAKEVEN_BAND_PCT:
                        trade["status"] = "WIN"
                    elif close_ret < -BREAKEVEN_BAND_PCT:
                        trade["status"] = "LOSS"
                    else:
                        trade["status"] = "BREAKEVEN"

                    trade["exit_reason"] = (
                        "Trailing Stop (Daily Close)"
                        if trade.get("breakeven_armed")
                        else "Initial SL (Daily Close)"
                    )
                else:
                    if float(trade.get("mfe_pct", 0.0)) >= be_trigger_pct:
                        trade["hit_2r"] = True
                        trade["breakeven_armed"] = True

                    if trade.get("breakeven_armed"):
                        trail_stop = round(float(trade["peak_price"]) * (1.0 - trail_pct / 100.0), 2)
                        trade["active_stop"] = round(max(active_stop, entry_price, trail_stop), 2)

            trade["last_bar_date"] = bar_str
            trade_touched = True

            if trade.get("status") != "OPEN" and sessions >= POST_EXIT_OBSERVE_SESSIONS:
                trade["tracking_complete"] = True
                break

        if trade_touched:
            updated_count += 1

    print(f"[+] Journal Engine refreshed {updated_count}/{len(trades)} breakout trade(s).")

def compute_segment_stats(trades, item_type, month_key, funnel_bucket):
    seg_trades = [t for t in trades if t.get("item_type") == item_type]
    new_this_month = [t for t in seg_trades if str(t.get("breakout_date", "")).startswith(month_key)]
    open_trades = [t for t in seg_trades if t.get("status") == "OPEN"]
    closed_all = [t for t in seg_trades if t.get("status") in ["WIN", "LOSS", "BREAKEVEN"]]
    closed_month = [t for t in closed_all if str(t.get("exit_date", "")).startswith(month_key)]

    wins = [t for t in closed_all if t.get("status") == "WIN"]
    losses = [t for t in closed_all if t.get("status") == "LOSS"]
    breakevens = [t for t in closed_all if t.get("status") == "BREAKEVEN"]

    decided = len(wins) + len(losses)
    win_rate = round((len(wins) / decided) * 100.0, 1) if decided > 0 else None

    avg_win = round(sum(float(t["realized_pct"]) for t in wins) / len(wins), 2) if wins else None
    avg_loss = round(sum(float(t["realized_pct"]) for t in losses) / len(losses), 2) if losses else None

    gross_profit = sum(float(t["realized_pct"]) for t in wins)
    gross_loss = abs(sum(float(t["realized_pct"]) for t in losses))
    if gross_loss > 0:
        profit_factor = round(gross_profit / gross_loss, 2)
    elif gross_profit > 0:
        profit_factor = 99.0
    else:
        profit_factor = None

    avg_mfe = round(sum(float(t.get("mfe_pct", 0)) for t in seg_trades) / len(seg_trades), 2) if seg_trades else None
    avg_mae = round(sum(float(t.get("mae_pct", 0)) for t in seg_trades) / len(seg_trades), 2) if seg_trades else None
    avg_6m_peak = round(sum(float(t.get("true_6m_peak_pct", 0)) for t in seg_trades) / len(seg_trades), 2) if seg_trades else None

    best_runner = max(seg_trades, key=lambda t: float(t.get("true_6m_peak_pct", t.get("mfe_pct", 0)))) if seg_trades else None
    worst_fakeout = min(losses, key=lambda t: float(t.get("realized_pct", 0))) if losses else None

    sq_key = "stock_squeezes" if item_type == "STOCK" else "sector_squeezes"
    bo_key = "stock_breakouts" if item_type == "STOCK" else "sector_breakouts"
    sq_count = len(funnel_bucket.get(sq_key, []))
    bo_count = len(funnel_bucket.get(bo_key, []))
    conv_pct = round((bo_count / sq_count) * 100.0, 1) if sq_count > 0 else None

    return {
        "month_squeezes": sq_count,
        "month_breakouts": bo_count,
        "conversion_pct": conv_pct,
        "new_breakouts_count": len(new_this_month),
        "closed_this_month_count": len(closed_month),
        "open_count": len(open_trades),
        "total_logged": len(seg_trades),
        "closed_total": len(closed_all),
        "wins": len(wins),
        "losses": len(losses),
        "breakevens": len(breakevens),
        "win_rate_pct": win_rate,
        "avg_win_pct": avg_win,
        "avg_loss_pct": avg_loss,
        "profit_factor": profit_factor,
        "avg_mfe_pct": avg_mfe,
        "avg_mae_pct": avg_mae,
        "avg_true_6m_peak_pct": avg_6m_peak,
        "best_runner": (
            f"{best_runner['symbol']} (+{float(best_runner.get('true_6m_peak_pct', 0)):.1f}% peak)"
            if best_runner else "N/A"
        ),
        "worst_fakeout": (
            f"{worst_fakeout['symbol']} ({float(worst_fakeout.get('realized_pct', 0)):.1f}%)"
            if worst_fakeout else "N/A"
        )
    }

def format_segment_lines(title_label, stats):
    conv_str = f"{stats['conversion_pct']:.1f}%" if stats["conversion_pct"] is not None else "N/A"
    wr_str = f"{stats['win_rate_pct']:.1f}%" if stats["win_rate_pct"] is not None else "N/A"
    aw_str = f"+{stats['avg_win_pct']:.2f}%" if stats["avg_win_pct"] is not None else "N/A"
    al_str = f"{stats['avg_loss_pct']:.2f}%" if stats["avg_loss_pct"] is not None else "N/A"
    pf_str = (
        "∞" if stats["profit_factor"] == 99.0
        else (f"{stats['profit_factor']:.2f}" if stats["profit_factor"] is not None else "N/A")
    )
    mfe_str = f"+{stats['avg_mfe_pct']:.2f}%" if stats["avg_mfe_pct"] is not None else "N/A"
    mae_str = f"{stats['avg_mae_pct']:.2f}%" if stats["avg_mae_pct"] is not None else "N/A"
    pk_str = f"+{stats['avg_true_6m_peak_pct']:.2f}%" if stats["avg_true_6m_peak_pct"] is not None else "N/A"

    return [
        f"**{title_label}**",
        f"• Squeeze-to-Breakout Ratio (Month): **{stats['month_breakouts']} / {stats['month_squeezes']} ({conv_str})**",
        f"• Month Activity: {stats['new_breakouts_count']} New Breakout(s) | {stats['closed_this_month_count']} Closed | {stats['open_count']} Currently Open",
        f"• Cumulative Closed ({stats['closed_total']}): **{stats['wins']}W / {stats['losses']}L / {stats['breakevens']}BE** | Win Rate: **{wr_str}** | PF: **{pf_str}**",
        f"• Avg Win / Avg Loss: {aw_str} / {al_str}",
        f"• Edge Path (All {stats['total_logged']} Logged): Avg MFE {mfe_str} | Avg MAE {mae_str} | Avg True 6M Peak {pk_str}",
        f"• Standouts: Best **{stats['best_runner']}** | Worst **{stats['worst_fakeout']}**",
        ""
    ]

def maybe_generate_and_post_monthly_scorecard(journal, target_date, force=False):
    if not ENABLE_MONTHLY_SCORECARD:
        return False
    if not force and not is_last_day_of_month(target_date):
        return False

    month_key = target_date.strftime("%Y-%m")
    if not force and journal.get("meta", {}).get("last_scorecard_month") == month_key:
        print(f"[*] Monthly Scorecard for {month_key} already sent. Skipping duplicate.")
        return False

    month_label = target_date.strftime("%B %Y")
    funnel_bucket = ensure_funnel_month(journal, month_key)
    trades = journal.get("trades", [])

    stock_stats = compute_segment_stats(trades, "STOCK", month_key, funnel_bucket)
    sector_stats = compute_segment_stats(trades, "SECTOR", month_key, funnel_bucket)

    scorecard_record = {
        "month": month_key,
        "generated_date": datetime.now(tz=IST).strftime("%Y-%m-%d"),
        "stock_squeezes": stock_stats["month_squeezes"],
        "stock_breakouts": stock_stats["month_breakouts"],
        "stock_conversion_pct": stock_stats["conversion_pct"],
        "stock_open": stock_stats["open_count"],
        "stock_wins": stock_stats["wins"],
        "stock_losses": stock_stats["losses"],
        "stock_breakevens": stock_stats["breakevens"],
        "stock_win_rate_pct": stock_stats["win_rate_pct"],
        "stock_avg_win_pct": stock_stats["avg_win_pct"],
        "stock_avg_loss_pct": stock_stats["avg_loss_pct"],
        "stock_profit_factor": stock_stats["profit_factor"],
        "stock_avg_mfe_pct": stock_stats["avg_mfe_pct"],
        "stock_avg_mae_pct": stock_stats["avg_mae_pct"],
        "stock_avg_6m_peak_pct": stock_stats["avg_true_6m_peak_pct"],
        "stock_best_runner": stock_stats["best_runner"],
        "sector_squeezes": sector_stats["month_squeezes"],
        "sector_breakouts": sector_stats["month_breakouts"],
        "sector_conversion_pct": sector_stats["conversion_pct"],
        "sector_open": sector_stats["open_count"],
        "sector_wins": sector_stats["wins"],
        "sector_losses": sector_stats["losses"],
        "sector_breakevens": sector_stats["breakevens"],
        "sector_win_rate_pct": sector_stats["win_rate_pct"],
        "sector_profit_factor": sector_stats["profit_factor"],
        "sector_avg_6m_peak_pct": sector_stats["avg_true_6m_peak_pct"],
        "sector_best_runner": sector_stats["best_runner"]
    }

    scorecards = [s for s in journal.get("monthly_scorecards", []) if s.get("month") != month_key]
    scorecards.append(scorecard_record)
    scorecards.sort(key=lambda s: s.get("month", ""))
    journal["monthly_scorecards"] = scorecards

    if not force:
        journal["meta"]["last_scorecard_month"] = month_key

    stock_lines = [
        f"🏆 **MONTHLY STOCK BREAKOUT SCORECARD — {month_label}**",
        f"*Rules: -{STOCK_INITIAL_SL_PCT:g}% Initial SL (Daily Close) | +{STOCK_BE_TRIGGER_PCT:g}% BE | {STOCK_TRAIL_PCT:g}% Peak Trail*",
        ""
    ]
    stock_lines.extend(format_segment_lines("📈 STOCKS (2Y+ Multi-Year Breakouts)", stock_stats))

    if DISCORD_STOCK_WEBHOOK:
        post_chunked_text(DISCORD_STOCK_WEBHOOK, stock_lines, f"Monthly Stock Scorecard ({month_key})")
        print(f"[+] Sent Monthly Stock Breakout Scorecard for {month_label}.")
    else:
        print("[-] DISCORD_WEBHOOK not configured for Monthly Stock Scorecard.")

    sector_lines = [
        f"🏆 **MONTHLY SECTOR BREAKOUT SCORECARD — {month_label}**",
        f"*Rules: -{SECTOR_INITIAL_SL_PCT:g}% Initial SL (Daily Close) | +{SECTOR_BE_TRIGGER_PCT:g}% BE | {SECTOR_TRAIL_PCT:g}% Peak Trail*",
        ""
    ]
    sector_lines.extend(format_segment_lines("🧭 SECTORS (1–10Y Multi-Year Breakouts)", sector_stats))

    if DISCORD_SECTOR_WEBHOOK:
        post_chunked_text(DISCORD_SECTOR_WEBHOOK, sector_lines, f"Monthly Sector Scorecard ({month_key})")
        print(f"[+] Sent Monthly Sector Breakout Scorecard for {month_label}.")
    else:
        print("[-] DISCORD_SECTOR_WEBHOOK not configured for Monthly Sector Scorecard.")

    return True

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
            print(
                f"[+] Synced {len(payload['trades'])} trade(s), "
                f"{len(payload['monthly_scorecards'])} scorecard(s){sq_msg} to Google Sheets."
            )
        else:
            send_error_to_discord(
                f"Google Sheets webhook returned {res.status_code}: {res.text[:500]}",
                context="Google Sheets Sync"
            )
    except Exception as e:
        print(f"[-] Google Sheets sync failed: {e}")
        send_error_to_discord(traceback.format_exc(), context="Google Sheets Sync")

def run_month_end_scorecard_only(today_date):
    if not ENABLE_JOURNAL_ENGINE or not ENABLE_MONTHLY_SCORECARD:
        return
    journal = load_journal()
    posted = maybe_generate_and_post_monthly_scorecard(journal, today_date)
    if posted:
        journal["meta"]["last_updated"] = today_date.strftime("%Y-%m-%d")
        save_journal(journal)
        sync_journal_to_gsheet(journal)

def run_manual_scorecard_mode(mode_name, today_date):
    if not ENABLE_JOURNAL_ENGINE or not ENABLE_MONTHLY_SCORECARD:
        print("[-] Journal or Monthly Scorecard is disabled.")
        return

    if mode_name == "Monthly Scorecard Only (Previous Month)":
        target_date = today_date.replace(day=1) - timedelta(days=1)
    else:
        target_date = today_date

    print(f"[*] Running standalone Monthly Scorecard for {target_date.strftime('%B %Y')}...")
    journal = load_journal()
    posted = maybe_generate_and_post_monthly_scorecard(journal, target_date, force=True)
    if posted:
        journal["meta"]["last_updated"] = today_date.strftime("%Y-%m-%d")
        save_journal(journal)
        sync_journal_to_gsheet(journal)

def run_sync_sheet_only(ist_now):
    print("[*] Sync Sheet Only mode: pushing current watchlist.json & journal.json to Google Sheets...")
    watchlist = load_watchlist()
    history = load_alert_history()
    journal = load_journal()
    updated_str = ist_now.strftime("%Y-%m-%d %H:%M IST")
    squeeze_rows = build_squeeze_radar_rows(watchlist, history, updated_str)
    sync_journal_to_gsheet(journal, squeeze_radar=squeeze_rows)

# ==============================================================================
# SECTOR UNIVERSE (29 INDICES)
# ==============================================================================
SECTOR_INDICES = [
    {"name": "NIFTY 50", "tv": "NSE:NIFTY"}, {"name": "BANKNIFTY", "tv": "NSE:BANKNIFTY"},
    {"name": "SENSEX", "tv": "BSE:SENSEX"}, {"name": "CNX500", "tv": "NSE:CNX500"},
    {"name": "CNXMIDCAP", "tv": "NSE:CNXMIDCAP"}, {"name": "CNXSMLLCAP", "tv": "NSE:CNXSMALLCAP"},
    {"name": "CNXIT", "tv": "NSE:CNXIT"}, {"name": "CNXAUTO", "tv": "NSE:CNXAUTO"},
    {"name": "CNXFMCG", "tv": "NSE:CNXFMCG"}, {"name": "CNXPHARMA", "tv": "NSE:CNXPHARMA"},
    {"name": "CNXMETAL", "tv": "NSE:CNXMETAL"}, {"name": "CNXREALTY", "tv": "NSE:CNXREALTY"},
    {"name": "CNXENERGY", "tv": "NSE:CNXENERGY"}, {"name": "CNXINFRA", "tv": "NSE:CNXINFRA"},
    {"name": "CNXMEDIA", "tv": "NSE:CNXMEDIA"}, {"name": "CNXFINANCE", "tv": "NSE:CNXFINANCE"},
    {"name": "CNXPSE", "tv": "NSE:CNXPSE"}, {"name": "CNXPSUBANK", "tv": "NSE:CNXPSUBANK"},
    {"name": "NIFTYPVTBANK", "tv": "NSE:NIFTYPVTBANK"}, {"name": "CNXCONSUMPTION", "tv": "NSE:CNXCONSUMPTION"},
    {"name": "CNXCOMMODITIES", "tv": "NSE:CNXCOMMODITIES"}, {"name": "CNXSERVICE", "tv": "NSE:CNXSERVICE"},
    {"name": "NIFTY_HEALTHCARE", "tv": "NSE:NIFTY_HEALTHCARE"}, {"name": "NIFTY_IND_TOURISM", "tv": "NSE:NIFTY_IND_TOURISM"},
    {"name": "NIFTY_IND_DEFENCE", "tv": "NSE:NIFTY_IND_DEFENCE"}, {"name": "NIFTY_OIL_AND_GAS", "tv": "NSE:NIFTY_OIL_AND_GAS"},
    {"name": "NIFTY_RURAL", "tv": "NSE:NIFTY_RURAL"}, {"name": "NIFTY_EV", "tv": "NSE:NIFTY_EV"},
    {"name": "NIFTY_CONSR_DURBL", "tv": "NSE:NIFTY_CONSR_DURBL"}
]

def save_watchlist(qualified_items):
    watchlist = []
    for q in qualified_items:
        # Strict safeguard: NEVER arm live watchdog with Friday momentum sectors
        if q.get("alert_type") == "MOMENTUM":
            continue

        item_data = {
            "symbol": q["symbol"],
            "tv_symbol": q["tv_symbol"],
            "yf_symbol": tv_to_yf(q["tv_symbol"]) if q["item_type"] == "STOCK" else None,
            "target": round(float(q["lifetime_high"]), 2),
            "current_price": round(float(q["current_price"]), 2),
            "distance_pct": round(float(q["distance_pct"]), 2),
            "lh_date": q["lh_date"],
            "age_years": round(float(q.get("age_years", 0)), 2),
            "item_type": q["item_type"]
        }
        if q["item_type"] == "STOCK":
            item_data["sector"] = q.get("sector") or ""
            item_data["total_revenue"] = float(q["total_revenue"]) if q.get("total_revenue") is not None else None
            item_data["net_income"] = float(q["net_income"]) if q.get("net_income") is not None else None
            item_data["ebitda"] = float(q["ebitda"]) if q.get("ebitda") is not None else None
            item_data["eps"] = round_or_none(q.get("eps"))

        watchlist.append(item_data)

    with open(WATCHLIST_FILE, "w") as f:
        json.dump(watchlist, f, indent=4)
    print(f"\n[+] Saved {len(watchlist)} squeeze candidate(s) to {WATCHLIST_FILE} for watchdog.")
    return watchlist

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
        send_error_to_discord(error_details, context="TradingView Login")

def capture_breakout_chart(page, tv_symbol, timeframe="1W"):
    print(f"📸 Generating weekly chart snapshot for {tv_symbol}...")
    formatted_symbol = tv_symbol.replace(":", "%3A")
    url = f"https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval={timeframe}&theme=light"
    screenshot_path = f"{tv_symbol.replace(':', '_')}_weekly.png"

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

def send_alert_to_discord(tv_symbol, image_path, q):
    target_webhook = DISCORD_STOCK_WEBHOOK if q["item_type"] == "STOCK" else DISCORD_SECTOR_WEBHOOK
    if not target_webhook:
        if os.path.exists(image_path):
            os.remove(image_path)
        return False

    formatted_symbol = tv_symbol.replace(":", "%3A")
    tv_link = f"<https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval=1W>"

    if q["item_type"] == "STOCK":
        sector_name = str(q.get("sector") or "").strip()
        sector_badge = f" `[{sector_name}]`" if sector_name else ""
        title = f"🚨 **MULTI-YEAR SQUEEZE DETECTED: {q['symbol']}**{sector_badge}"
        body = (
            f"• Current Price: ₹{q['current_price']:.2f}\n"
            f"• Lifetime High: ₹{q['lifetime_high']:.2f} (Hit: {q['lh_date']})\n"
            f"• Ceiling Age: {q['age_years']:.2f} Y\n"
            f"• Squeeze Gap: {q['distance_pct']:.2f}%\n\n"
            f"**VERIFIED FUNDAMENTALS (TTM)**\n"
            f"• Total Revenue: {format_crores(q.get('total_revenue'))}\n"
            f"• Net Income (PAT): {format_crores(q.get('net_income'))}\n"
            f"• EBITDA: {format_crores(q.get('ebitda'))}\n"
            f"• EPS: {format_eps(q.get('eps'))}\n"
        )
    else:
        title = f"🚨 **1-10 YEAR SECTOR SQUEEZE: {q['symbol']}**"
        body = (
            f"• Current Level: {q['current_price']:.2f}\n"
            f"• Absolute Max High: {q['lifetime_high']:.2f} (Hit: {q['lh_date']})\n"
            f"• Ceiling Age: {q['age_years']:.2f} Y\n"
            f"• Proximity to Max High: {q['distance_pct']:.2f}%\n"
        )

    sent_ok = False
    try:
        with open(image_path, "rb") as f:
            files = {"file": (os.path.basename(image_path), f, "image/png")}
            payload = {
                "content": (
                    f"{title}\n\n"
                    f"**TECHNICAL**\n{body}\n"
                    f"**CHART**\n*Attached: Weekly (1W) timeframe chart.*\n\n"
                    f"📊 **Interactive Chart:** {tv_link}"
                )
            }
            res = requests.post(target_webhook, data=payload, files=files, timeout=25)
            if res.status_code in [200, 204]:
                sent_ok = True
                print(f"[+] Sent Day 1 full alert for {q['symbol']}")
            else:
                send_error_to_discord(
                    f"Webhook returned status {res.status_code} for {q['symbol']}: {res.text}",
                    context="Discord POST Delivery"
                )
    except Exception as e:
        send_error_to_discord(f"Failed to post alert payload for {q['symbol']}: {e}", context="Discord POST Delivery")
    finally:
        if os.path.exists(image_path):
            os.remove(image_path)

    return sent_ok

def send_daily_radar_to_discord(radar_items, item_type):
    if not radar_items:
        return

    target_webhook = DISCORD_STOCK_WEBHOOK if item_type == "STOCK" else DISCORD_SECTOR_WEBHOOK
    if not target_webhook:
        print(f"[-] Webhook missing for {item_type} daily radar.")
        return

    sorted_items = sorted(radar_items, key=lambda x: x["distance_pct"])
    label = "STOCKS" if item_type == "STOCK" else "SECTORS"
    header = f"📋 **DAILY SQUEEZE RADAR — {label} ({len(sorted_items)} Armed)**\n"

    lines = []
    for idx, q in enumerate(sorted_items, start=1):
        formatted_symbol = q["tv_symbol"].replace(":", "%3A")
        tv_url = f"https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval=1W"

        if CLICKABLE_RADAR_LINKS:
            name_str = f"**[{q['symbol']}](<{tv_url}>)**"
        else:
            name_str = f"**{q['symbol']}**"

        sector_name = str(q.get("sector") or "").strip()
        sector_badge = f" `[{sector_name}]`" if (item_type == "STOCK" and sector_name) else ""

        if item_type == "STOCK":
            price_str = f"₹{q['current_price']:,.2f}"
            ath_str = f"₹{q['lifetime_high']:,.2f}"
        else:
            price_str = f"{q['current_price']:,.2f}"
            ath_str = f"{q['lifetime_high']:,.2f}"

        if q.get("is_reentry"):
            line = f"{idx}. {name_str}{sector_badge} — {price_str} | **{q['distance_pct']:.2f}% away** *(Re-entered)* | ATH: {ath_str}"
        else:
            day_num = q.get("days_in_zone", 2)
            line = f"{idx}. {name_str}{sector_badge} — {price_str} | **{q['distance_pct']:.2f}% away** | ATH: {ath_str} | Day {day_num}"

        lines.append(line)

    chunks = []
    current_msg = header
    for line in lines:
        if len(current_msg) + len(line) + 1 > 1900:
            chunks.append(current_msg.rstrip())
            current_msg = line + "\n"
        else:
            current_msg += line + "\n"
    if current_msg.strip():
        chunks.append(current_msg.rstrip())

    for msg in chunks:
        try:
            res = requests.post(target_webhook, json={"content": msg}, timeout=15)
            if res.status_code in [200, 204]:
                print(f"[+] Sent {label} Daily Squeeze Radar ({len(sorted_items)} item(s)).")
            else:
                send_error_to_discord(
                    f"Radar webhook returned {res.status_code}: {res.text}",
                    context=f"Daily Radar ({label})"
                )
        except Exception as e:
            send_error_to_discord(f"Failed to send {label} Daily Radar: {e}", context=f"Daily Radar ({label})")

def post_chunked_text(webhook_url, lines, context_label):
    if not webhook_url or not lines:
        return

    chunks = []
    current_msg = ""
    for line in lines:
        if len(current_msg) + len(line) + 1 > 1900:
            chunks.append(current_msg.rstrip())
            current_msg = line + "\n"
        else:
            current_msg += line + "\n"
    if current_msg.strip():
        chunks.append(current_msg.rstrip())

    for msg in chunks:
        try:
            res = requests.post(webhook_url, json={"content": msg}, timeout=15)
            if res.status_code not in [200, 204]:
                send_error_to_discord(
                    f"{context_label} webhook returned {res.status_code}: {res.text}",
                    context=context_label
                )
        except Exception as e:
            send_error_to_discord(f"Failed to send {context_label}: {e}", context=context_label)

def send_friday_fresh_ath_to_discord(fresh_ath_items):
    if not fresh_ath_items or not DISCORD_SECTOR_WEBHOOK:
        return

    lines = [f"🔥 **SECTOR AT / FRESH ALL-TIME HIGH ({len(fresh_ath_items)}) — Info Only**"]
    for idx, q in enumerate(fresh_ath_items, start=1):
        formatted_symbol = q["tv_symbol"].replace(":", "%3A")
        tv_url = f"https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval=1W"
        name_str = f"**[{q['symbol']}](<{tv_url}>)**" if CLICKABLE_RADAR_LINKS else f"**{q['symbol']}**"
        price_str = f"{q['current_price']:,.2f}"
        ath_str = f"{q['lifetime_high']:,.2f}"
        if q["distance_pct"] <= 0.05:
            lines.append(f"{idx}. {name_str} — {price_str} | **Fresh ATH** (High: {ath_str})")
        else:
            lines.append(f"{idx}. {name_str} — {price_str} | **Fresh ATH** ({q['distance_pct']:.2f}% off intraday high: {ath_str})")

    post_chunked_text(DISCORD_SECTOR_WEBHOOK, lines, "Friday Fresh ATH Sectors")
    print(f"[+] Sent Friday Fresh ATH text list ({len(fresh_ath_items)} sector(s)).")

def send_friday_near_ath_text_to_discord(near_ath_items):
    if not near_ath_items or not DISCORD_SECTOR_WEBHOOK:
        return

    lines = [f"📈 **SECTOR NEAR ALL-TIME HIGH (< {FRIDAY_MOMENTUM_MAX_GAP_PCT:g}% Away) ({len(near_ath_items)}) — Info Only**"]
    for idx, q in enumerate(near_ath_items, start=1):
        formatted_symbol = q["tv_symbol"].replace(":", "%3A")
        tv_url = f"https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval=1W"
        name_str = f"**[{q['symbol']}](<{tv_url}>)**" if CLICKABLE_RADAR_LINKS else f"**{q['symbol']}**"
        price_str = f"{q['current_price']:,.2f}"
        ath_str = f"{q['lifetime_high']:,.2f}"
        lines.append(f"{idx}. {name_str} — {price_str} | **{q['distance_pct']:.2f}% away** | ATH: {ath_str} (Hit: {q['lh_date']})")

    post_chunked_text(DISCORD_SECTOR_WEBHOOK, lines, "Friday Near ATH Sectors")
    print(f"[+] Sent Friday Near ATH text list ({len(near_ath_items)} sector(s)).")

def send_friday_near_ath_chart_to_discord(tv_symbol, image_path, q):
    if not DISCORD_SECTOR_WEBHOOK:
        if os.path.exists(image_path):
            os.remove(image_path)
        return False

    formatted_symbol = tv_symbol.replace(":", "%3A")
    tv_link = f"<https://www.tradingview.com/chart/?symbol={formatted_symbol}&interval=1W>"

    title = f"📈 **SECTOR NEAR ALL-TIME HIGH (< {FRIDAY_MOMENTUM_MAX_GAP_PCT:g}%): {q['symbol']}**"
    body = (
        f"• Current Level: {q['current_price']:.2f}\n"
        f"• Absolute Max High: {q['lifetime_high']:.2f} (Hit: {q['lh_date']})\n"
        f"• Ceiling Age: {q['age_years']:.2f} Y\n"
        f"• Distance to ATH: {q['distance_pct']:.2f}%\n"
        f"• Mode: Friday Visual Scan (Info Only)\n"
    )

    sent_ok = False
    try:
        with open(image_path, "rb") as f:
            files = {"file": (os.path.basename(image_path), f, "image/png")}
            payload = {
                "content": (
                    f"{title}\n\n"
                    f"**TECHNICAL**\n{body}\n"
                    f"**CHART**\n*Attached: Weekly (1W) timeframe chart.*\n\n"
                    f"📊 **Interactive Chart:** {tv_link}"
                )
            }
            res = requests.post(DISCORD_SECTOR_WEBHOOK, data=payload, files=files, timeout=25)
            if res.status_code in [200, 204]:
                sent_ok = True
                print(f"[+] Sent Friday Near ATH chart alert for {q['symbol']}")
            else:
                send_error_to_discord(
                    f"Webhook returned status {res.status_code} for {q['symbol']}: {res.text}",
                    context="Friday Near ATH Chart Delivery"
                )
    except Exception as e:
        send_error_to_discord(
            f"Failed to post Friday Near ATH chart for {q['symbol']}: {e}",
            context="Friday Near ATH Chart Delivery"
        )
    finally:
        if os.path.exists(image_path):
            os.remove(image_path)

    return sent_ok

def tv_to_yf(tv_symbol):
    return f"{tv_symbol.split(':')[-1].strip().replace('_', '-')}.NS"

def fetch_tv_candidates(limit_size):
    nse_sector_map = fetch_nse_sector_map()
    url = "https://scanner.tradingview.com/india/scan"
    columns = [
        "name",
        "close",
        "volume",
        "market_cap_basic",
        "High.All",
        "total_revenue_ttm",
        "net_income_ttm",
        "ebitda_ttm",
        "earnings_per_share_basic_ttm",
        "fundamental_currency_code",
        "sector",
        "industry"
    ]
    payload = {
        "markets": ["india"],
        "symbols": {"query": {"types": []}, "tickers": []},
        "options": {"lang": "en"},
        "price_conversion": {"to_symbol": False},
        "columns": columns,
        "filter": [
            {"left": "exchange", "operation": "in_range", "right": ["NSE"]},
            {"left": "type", "operation": "in_range", "right": ["stock"]},
            {"left": "close", "operation": "greater", "right": 50},
            {"left": "volume", "operation": "greater", "right": 50000},
            {"left": "net_income_ttm", "operation": "greater", "right": 0},
            {"left": "total_revenue_ttm", "operation": "greater", "right": 0}
        ],
        "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc"},
        "range": [0, limit_size]
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Content-Type": "application/json"
    }

    try:
        res = requests.post(url, json=payload, headers=headers, timeout=30)
        res.raise_for_status()
        data = res.json().get("data", [])

        candidates = []
        for item in data:
            row = dict(zip(columns, item.get("d", [])))
            name = str(row.get("name") or "")
            close = float(row.get("close") or 0)
            high_all = float(row.get("High.All") or 0)
            if "RR" in name or "INVIT" in name or name in ["NHIT", "VERTIS", "KRT", "EMBASSY"]:
                continue

            curr_code = str(row.get("fundamental_currency_code") or "INR").upper()
            is_usd = (curr_code == "USD")

            total_rev_inr = to_inr_value(row.get("total_revenue_ttm"), is_usd)
            net_inc_inr = to_inr_value(row.get("net_income_ttm"), is_usd)
            ebitda_inr = to_inr_value(row.get("ebitda_ttm"), is_usd)
            eps_inr = to_inr_value(row.get("earnings_per_share_basic_ttm"), is_usd)

            # Minimum ₹10 Cr TTM revenue & positive TTM net income (post currency normalization)
            if total_rev_inr is None or total_rev_inr <= 100_000_000:
                continue
            if net_inc_inr is None or net_inc_inr <= 0:
                continue

            if close > 0 and high_all > 0 and (((high_all - close) / high_all) * 100.0) <= 15.0:
                candidates.append({
                    "tv_symbol": str(item.get("s") or ""),
                    "name": name,
                    "sector": resolve_stock_sector(name, row.get("sector"), row.get("industry"), nse_sector_map),
                    "close": close,
                    "total_revenue": total_rev_inr,
                    "net_income": net_inc_inr,
                    "ebitda": ebitda_inr,
                    "eps": eps_inr
                })
        return candidates
    except Exception:
        send_error_to_discord(traceback.format_exc(), context="TV Screener Query")
        return []

def analyze_stock(c, df):
    if df is None or len(df) < 500: return None
    ist_now = datetime.now(tz=IST)
    if df.index[-1].date() == ist_now.date() and ist_now.time() < datetime.strptime("15:30", "%H:%M").time():
        df = df.iloc[:-1]

    current_price = float(df["Close"].iloc[-1])
    lifetime_high = float(df["High"].max())
    lh_idx = df["High"].idxmax()
    age_years = (ist_now.date() - lh_idx.date()).days / 365.25
    distance_pct = ((lifetime_high - current_price) / lifetime_high) * 100.0

    # 5.00% Limit for Stocks (2+ Year ATH Age)
    if age_years < 2.0 or not (0.00 <= distance_pct <= 5.00): return None
    if (df.loc[lh_idx:]["Close"] > lifetime_high).any(): return None

    return {
        "symbol": c["name"],
        "tv_symbol": c["tv_symbol"],
        "sector": c.get("sector", ""),
        "current_price": current_price,
        "lifetime_high": lifetime_high,
        "lh_date": lh_idx.date().strftime("%d-%b-%Y"),
        "age_years": age_years,
        "distance_pct": distance_pct,
        "total_revenue": c.get("total_revenue"),
        "net_income": c.get("net_income"),
        "ebitda": c.get("ebitda"),
        "eps": c.get("eps"),
        "item_type": "STOCK"
    }

def analyze_sector(idx, df, is_friday):
    if df is None or len(df) < 250: return None
    today = datetime.now(tz=IST).date()
    last_bar_date = df.index[-1].date()

    current_price = float(df["Close"].iloc[-1])
    lifetime_high = float(df["High"].max())
    lh_idx = df["High"].idxmax()
    age_years = (today - lh_idx.date()).days / 365.25
    distance_pct = ((lifetime_high - current_price) / lifetime_high) * 100.0

    if not (0.00 <= distance_pct <= 5.00): return None

    is_multi_year = (1.0 <= age_years <= 10.0) and not (df.loc[lh_idx:]["Close"] > lifetime_high).any()

    if is_multi_year:
        alert_type = "SQUEEZE"
        momentum_tier = None
    elif (
        age_years < 1.0
        and is_friday
        and ENABLE_FRIDAY_MOMENTUM
        and distance_pct < FRIDAY_MOMENTUM_MAX_GAP_PCT
    ):
        alert_type = "MOMENTUM"
        is_fresh_ath = (lh_idx.date() == last_bar_date) or (distance_pct <= 0.10)
        momentum_tier = "FRESH_ATH" if is_fresh_ath else "NEAR_ATH"
    else:
        return None

    return {
        "symbol": idx["name"],
        "tv_symbol": idx["tv"],
        "current_price": current_price,
        "lifetime_high": lifetime_high,
        "lh_date": lh_idx.date().strftime("%d-%b-%Y"),
        "age_years": age_years,
        "distance_pct": distance_pct,
        "item_type": "SECTOR",
        "alert_type": alert_type,
        "momentum_tier": momentum_tier
    }

def run_scan():
    all_qualified = []            # True multi-year squeezes ONLY (stocks + 1-10Y squeeze sectors)
    friday_momentum_sectors = []  # Info-only Friday ATH leaders (< 1% gap; never saved to watchlist/history)
    ist_now = datetime.now(tz=IST)
    today_date = ist_now.date()
    today_str = today_date.strftime("%Y-%m-%d")
    updated_str = ist_now.strftime("%Y-%m-%d %H:%M IST")
    month_key = today_date.strftime("%Y-%m")
    history = load_alert_history()

    try:
        tv = TvDatafeed()
    except Exception as e:
        print(f"[-] Failed to initialize TradingView feed: {e}")
        tv = None

    print("\n[Pass 1] Scanning Top 500 NSE stocks by Market Cap (TTM Fundamentals)...")
    stock_cands = fetch_tv_candidates(500)
    for c in stock_cands:
        try:
            ticker = yf.Ticker(tv_to_yf(c["tv_symbol"]))
            df = ticker.history(period="max", auto_adjust=False)

            if df is not None and not df.empty:
                res = analyze_stock(c, df)
                if res: all_qualified.append(res)
        except Exception as e:
            print(f"[-] Data error for {c['name']}: {e}")

    print("\n[Pass 2] Scanning 29 Sector & Thematic Indices via TradingView...")
    if tv:
        is_friday = (ist_now.weekday() == 4)
        for idx in SECTOR_INDICES:
            exchange, symbol = idx["tv"].split(":")
            try:
                df = tv.get_hist(symbol=symbol, exchange=exchange, interval=Interval.in_daily, n_bars=3000)
                if df is not None and not df.empty:
                    df.rename(columns={'open': 'Open', 'high': 'High', 'low': 'Low', 'close': 'Close'}, inplace=True)
                    res = analyze_sector(idx, df, is_friday)
                    if res:
                        if res.get("alert_type") == "MOMENTUM":
                            friday_momentum_sectors.append(res)
                        else:
                            all_qualified.append(res)
            except Exception:
                pass

    qualified_keys = set()
    new_full_alerts = []
    radar_stocks = []
    radar_sectors = []

    for q in sorted(all_qualified, key=lambda x: x["distance_pct"]):
        key = q["tv_symbol"]
        qualified_keys.add(key)
        record = history.get(key)

        needs_full_chart = True
        if record and record.get("first_alert_date"):
            try:
                first_dt = datetime.strptime(record["first_alert_date"], "%Y-%m-%d").date()
                days_since_chart = (today_date - first_dt).days
                if ALERT_RESET_DAYS is None or days_since_chart < ALERT_RESET_DAYS:
                    needs_full_chart = False
            except Exception:
                needs_full_chart = True

        if needs_full_chart:
            new_full_alerts.append(q)
        else:
            was_active = record.get("active", False)
            last_seen = record.get("last_seen_date", "")

            if not was_active:
                days_in_zone = 1
                is_reentry = True
            elif last_seen == today_str:
                days_in_zone = int(record.get("days_in_zone", 1))
                is_reentry = bool(record.get("reentered_today", False))
            else:
                days_in_zone = int(record.get("days_in_zone", 1)) + 1
                is_reentry = False

            record["symbol"] = q["symbol"]
            record["item_type"] = q["item_type"]
            record["last_seen_date"] = today_str
            record["days_in_zone"] = days_in_zone
            record["active"] = True
            record["reentered_today"] = is_reentry
            record["ath_target"] = round(float(q["lifetime_high"]), 2)
            history[key] = record

            q["days_in_zone"] = days_in_zone
            q["is_reentry"] = is_reentry

            if q["item_type"] == "STOCK":
                radar_stocks.append(q)
            else:
                radar_sectors.append(q)

    expired_keys = []
    for key, record in history.items():
        if key not in qualified_keys:
            record["active"] = False
            record["reentered_today"] = False
            if ALERT_RESET_DAYS is not None and record.get("first_alert_date"):
                try:
                    first_dt = datetime.strptime(record["first_alert_date"], "%Y-%m-%d").date()
                    if (today_date - first_dt).days >= ALERT_RESET_DAYS:
                        expired_keys.append(key)
                except Exception:
                    pass
    for key in expired_keys:
        del history[key]

    friday_fresh_ath = sorted(
        [q for q in friday_momentum_sectors if q.get("momentum_tier") == "FRESH_ATH"],
        key=lambda x: x["distance_pct"]
    )
    friday_near_ath = sorted(
        [q for q in friday_momentum_sectors if q.get("momentum_tier") == "NEAR_ATH"],
        key=lambda x: x["distance_pct"]
    )

    def post_text_summaries():
        if radar_stocks:
            send_daily_radar_to_discord(radar_stocks, "STOCK")
        if radar_sectors:
            send_daily_radar_to_discord(radar_sectors, "SECTOR")
        if friday_fresh_ath:
            send_friday_fresh_ath_to_discord(friday_fresh_ath)
        if friday_near_ath and not ENABLE_FRIDAY_NEAR_ATH_CHARTS:
            send_friday_near_ath_text_to_discord(friday_near_ath)

    near_ath_chart_items = friday_near_ath if ENABLE_FRIDAY_NEAR_ATH_CHARTS else []
    total_chart_jobs = len(new_full_alerts) + len(near_ath_chart_items)

    if total_chart_jobs > 0:
        print(
            f"\n[!] Initializing Visual Engine for {len(new_full_alerts)} Day 1 squeeze(s) "
            f"and {len(near_ath_chart_items)} Friday Near-ATH sector(s)..."
        )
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

            for q in new_full_alerts:
                try:
                    screenshot_path = capture_breakout_chart(page, q['tv_symbol'], timeframe="1W")
                    sent_ok = send_alert_to_discord(q['tv_symbol'], screenshot_path, q)
                    if sent_ok:
                        history[q["tv_symbol"]] = {
                            "symbol": q["symbol"],
                            "item_type": q["item_type"],
                            "first_alert_date": today_str,
                            "last_seen_date": today_str,
                            "days_in_zone": 1,
                            "active": True,
                            "reentered_today": False,
                            "ath_target": round(float(q["lifetime_high"]), 2)
                        }
                except Exception as e:
                    error_trace = traceback.format_exc()
                    print(f"[-] Failed to generate or send chart for {q['symbol']}: {e}")
                    send_error_to_discord(error_trace, context=f"Chart Snapshot ({q['symbol']})")

            post_text_summaries()

            for q in near_ath_chart_items:
                try:
                    screenshot_path = capture_breakout_chart(page, q['tv_symbol'], timeframe="1W")
                    send_friday_near_ath_chart_to_discord(q['tv_symbol'], screenshot_path, q)
                except Exception as e:
                    error_trace = traceback.format_exc()
                    print(f"[-] Failed to generate or send Friday Near-ATH chart for {q['symbol']}: {e}")
                    send_error_to_discord(error_trace, context=f"Friday Near ATH Chart ({q['symbol']})")

            browser.close()
    else:
        print("\n[*] No chart alerts needed today. Skipping Playwright visual engine.")
        post_text_summaries()

    if not all_qualified and not friday_momentum_sectors:
        print("\n0 Stocks and 0 Sectors met criteria today. Silent exit (no Discord post).")

    watchlist = save_watchlist(all_qualified)
    save_alert_history(history)
    squeeze_rows = build_squeeze_radar_rows(watchlist, history, updated_str)

    if ENABLE_JOURNAL_ENGINE:
        print("\n[Pass 3] Updating Breakout Performance Journal & Squeeze Radar Sheet...")
        journal = load_journal()
        record_monthly_squeezes(journal, all_qualified, month_key)
        update_journal_trades(journal, tv, ist_now)
        maybe_generate_and_post_monthly_scorecard(journal, today_date)
        journal["meta"]["last_updated"] = today_str
        save_journal(journal)
        sync_journal_to_gsheet(journal, squeeze_radar=squeeze_rows)

if __name__ == "__main__":
    try:
        ist_now = datetime.now(tz=IST)
        today_date = ist_now.date()
        today_str = today_date.strftime("%Y-%m-%d")

        if RUN_MODE == "Sync Sheet Only (Squeeze Radar & Journal)":
            run_sync_sheet_only(ist_now)
            sys.exit(0)

        if RUN_MODE in [
            "Monthly Scorecard Only (Previous Month)",
            "Monthly Scorecard Only (Current Month)"
        ]:
            run_manual_scorecard_mode(RUN_MODE, today_date)
            sys.exit(0)

        if ENABLE_HOLIDAY_INTERCEPTOR:
            status = get_indian_market_status(today_str)

            if status["is_weekend"] or not status["is_open"]:
                reason = "a weekend" if status["is_weekend"] else f"an Indian market holiday ({status['reason']})"
                if is_last_day_of_month(today_date):
                    print(f"Today ({today_str}) is {reason} AND month-end. Sending Monthly Scorecards before exiting.")
                    run_month_end_scorecard_only(today_date)
                else:
                    print(f"Today ({today_str}) is {reason}. Exiting silently.")
                sys.exit(0)

        run_scan()
    except SystemExit:
        raise
    except Exception:
        crit_err = traceback.format_exc()
        print("CRITICAL CRASH:\n", crit_err)
        send_error_to_discord(crit_err, context="Main Scanner Execution")
        sys.exit(1)
