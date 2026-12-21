"""
Self-contained TradingView WebSocket datafeed (drop-in replacement for tvDatafeed).
Lives directly inside the repository so external GitHub takedowns or PyPI yanks
can never break the workflows again.
"""

import enum
import json
import random
import re
import string
import time
from datetime import datetime

import pandas as pd
from websocket import create_connection


class Interval(enum.Enum):
    in_1_minute = "1"
    in_3_minute = "3"
    in_5_minute = "5"
    in_15_minute = "15"
    in_30_minute = "30"
    in_45_minute = "45"
    in_1_hour = "1H"
    in_2_hour = "2H"
    in_3_hour = "3H"
    in_4_hour = "4H"
    in_daily = "1D"
    in_weekly = "1W"
    in_monthly = "1M"


class TvDatafeed:
    __ws_url = "wss://data.tradingview.com/socket.io/websocket"

    def __init__(self, username=None, password=None):
        self.token = "unauthorized_user_token"
        self.ws_timeout = 15

    @staticmethod
    def _generate_session(prefix):
        chars = string.ascii_lowercase
        return prefix + "".join(random.choice(chars) for _ in range(12))

    @staticmethod
    def _prepend_header(msg):
        return f"~m~{len(msg)}~m~{msg}"

    @classmethod
    def _construct_message(cls, func, param_list):
        payload = json.dumps({"m": func, "p": param_list}, separators=(",", ":"))
        return cls._prepend_header(payload)

    def _send_message(self, ws, func, args):
        ws.send(self._construct_message(func, args))

    @staticmethod
    def _format_symbol(symbol, exchange, contract=None):
        if ":" in symbol:
            return symbol
        if contract is None:
            return f"{exchange}:{symbol}"
        if isinstance(contract, int):
            return f"{exchange}:{symbol}{contract}!"
        raise ValueError("Not a valid contract")

    def get_hist(
        self,
        symbol,
        exchange="NSE",
        interval=Interval.in_daily,
        n_bars=10,
        fut_contract=None,
        extended_session=False,
    ):
        formatted_symbol = self._format_symbol(symbol, exchange, fut_contract)
        interval_val = interval.value if isinstance(interval, enum.Enum) else str(interval)
        session_type = "extended" if extended_session else "regular"

        for attempt in range(2):
            ws = None
            try:
                ws = create_connection(
                    self.__ws_url,
                    header={"Origin": "https://data.tradingview.com"},
                    timeout=self.ws_timeout,
                )

                chart_session = self._generate_session("cs_")
                quote_session = self._generate_session("qs_")

                self._send_message(ws, "set_auth_token", [self.token])
                self._send_message(ws, "chart_create_session", [chart_session, ""])
                self._send_message(ws, "quote_create_session", [quote_session])
                self._send_message(
                    ws,
                    "quote_set_fields",
                    [
                        quote_session,
                        "ch", "chp", "current_session", "description",
                        "local_description", "language", "exchange", "fractional",
                        "is_tradable", "lp", "lp_time", "minmov", "minmove2",
                        "original_name", "pricescale", "pro_name", "short_name",
                        "type", "update_mode", "volume", "currency_code", "rchp", "rtc",
                    ],
                )
                self._send_message(
                    ws,
                    "quote_add_symbols",
                    [quote_session, formatted_symbol, {"flags": ["force_permission"]}],
                )
                self._send_message(ws, "quote_fast_symbols", [quote_session, formatted_symbol])
                self._send_message(
                    ws,
                    "resolve_symbol",
                    [
                        chart_session,
                        "symbol_1",
                        f'={{"symbol":"{formatted_symbol}","adjustment":"splits","session":"{session_type}"}}',
                    ],
                )
                self._send_message(
                    ws,
                    "create_series",
                    [chart_session, "s1", "s1", "symbol_1", interval_val, int(n_bars)],
                )
                self._send_message(ws, "switch_timezone", [chart_session, "exchange"])

                bars_by_ts = {}
                deadline = time.time() + self.ws_timeout

                while time.time() < deadline:
                    try:
                        chunk = ws.recv()
                    except Exception:
                        break

                    if not chunk:
                        break

                    done = False
                    for pkt in re.split(r"~m~\d+~m~", chunk):
                        if not pkt:
                            continue
                        if pkt.startswith("~h~"):
                            try:
                                ws.send(self._prepend_header(pkt))
                            except Exception:
                                pass
                            continue
                        if not pkt.startswith("{"):
                            continue

                        try:
                            obj = json.loads(pkt)
                        except json.JSONDecodeError:
                            continue

                        method = obj.get("m")
                        if method in ("timescale_update", "du"):
                            params = obj.get("p", [])
                            if len(params) > 1 and isinstance(params[1], dict):
                                for series in params[1].values():
                                    if isinstance(series, dict) and "s" in series:
                                        for bar in series.get("s", []):
                                            v = bar.get("v", [])
                                            if len(v) >= 5 and v[0] is not None:
                                                ts = float(v[0])
                                                raw_vol = v[5] if len(v) >= 6 else None
                                                vol = (
                                                    float(raw_vol)
                                                    if raw_vol is not None and abs(float(raw_vol)) < 1e30
                                                    else 0.0
                                                )
                                                bars_by_ts[ts] = {
                                                    "datetime": datetime.fromtimestamp(ts),
                                                    "symbol": formatted_symbol,
                                                    "open": float(v[1]),
                                                    "high": float(v[2]),
                                                    "low": float(v[3]),
                                                    "close": float(v[4]),
                                                    "volume": vol,
                                                }
                        elif method in ("series_completed", "symbol_error", "series_error"):
                            done = True
                            break

                    if done:
                        break

                if bars_by_ts:
                    rows = [bars_by_ts[ts] for ts in sorted(bars_by_ts)]
                    df = pd.DataFrame(rows)
                    df.set_index("datetime", inplace=True)
                    return df

            except Exception:
                if attempt == 0:
                    time.sleep(1)
            finally:
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass

        return None
