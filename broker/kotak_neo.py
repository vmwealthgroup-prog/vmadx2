"""Thin, defensive wrapper around the official Kotak Neo SDK v2 (neo_api_client).

SDK: pip install kotakneoapi  (https://github.com/Kotak-Neo/kotak-neo-python)
Kotak response field names can change between SDK versions, so every parser below
tries several keys and logs the raw response when it cannot understand it.
"""
import datetime as dt
import logging
import math
import time
import threading
from collections import deque

log = logging.getLogger("kotak")


def _first(d: dict, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return default


def _rows(resp):
    """Normalize Kotak SDK list responses without hiding broker-side errors."""
    if isinstance(resp, list):
        return resp
    if not isinstance(resp, dict):
        return []

    status = str(_first(resp, "stat", "status", "Status", default="")).strip().lower()
    if status in ("not_ok", "error", "failed", "failure"):
        detail = _first(resp, "emsg", "Error Message", "Error", "error", "message",
                        default="Kotak API returned an unsuccessful response")
        raise RuntimeError(f"Kotak API error: {detail}")

    error = _first(resp, "Error Message", "Error", "error_message", "error")
    if error not in (None, "", False):
        raise RuntimeError(f"Kotak API error: {error}")

    # SDK versions wrap order/position rows under different keys.
    for key in ("data", "message", "result", "orders", "orderBook",
                "order_book", "positions", "positionBook", "position_book", "records"):
        value = resp.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            rows = _rows(value)
            if rows:
                return rows

    # Some SDK responses return a single record instead of a list.
    if any(key in resp for key in ("nOrdNo", "order_id", "pSymbol", "trading_symbol")):
        return [resp]
    return []


class ExpiryRuleError(RuntimeError):
    """Expiry could not be determined or violates the min-days rule: skip the trade (paper too)."""


IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def parse_expiry(value):
    """Parse an expiry like 25DEC2026 / 25Dec2026 / 2026-12-25 into a date, else None."""
    v = str(value or "").strip()
    if not v:
        return None
    for fmt in ("%d%b%Y", "%d%B%Y", "%Y-%m-%d", "%d-%b-%Y", "%d%b%y"):
        try:
            return dt.datetime.strptime(v.title(), fmt).date()
        except ValueError:
            pass
    return None


class PositionParseError(RuntimeError):
    """Kotak positions response could not be understood (fail closed, never guess)."""


def _int_or_none(v):
    try:
        return int(float(v)) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def net_positions(rows, intraday_only: bool = True) -> dict:
    """Map {TRADING_SYMBOL_UPPER: net_qty} from Kotak position rows (buy - sell).

    Field names follow the Kotak Neo position book (trdSym, flBuyQty, flSellQty,
    cfBuyQty, cfSellQty, prod). They are NOT verified against a live account:
    if a row cannot be understood this raises PositionParseError so callers
    treat broker state as UNKNOWN instead of guessing.
    """
    out = {}
    for row in rows or []:
        if not isinstance(row, dict):
            raise PositionParseError(f"Unexpected position row type: {type(row).__name__}")
        sym = _first(row, "trdSym", "pTrdSymbol", "trading_symbol", "sym")
        if not sym:
            raise PositionParseError(f"Position row without a symbol: {str(row)[:200]}")
        prod = str(_first(row, "prod", "product", default="")).strip().upper()
        if intraday_only and prod and prod not in ("MIS", "INTRADAY"):
            continue
        buys = [_int_or_none(row.get(k)) for k in ("flBuyQty", "cfBuyQty", "buyQty")]
        sells = [_int_or_none(row.get(k)) for k in ("flSellQty", "cfSellQty", "sellQty")]
        if all(v is None for v in buys + sells):
            raise PositionParseError(f"Position row without quantity fields: {str(row)[:200]}")
        net = sum(v or 0 for v in buys) - sum(v or 0 for v in sells)
        key = str(sym).strip().upper()
        out[key] = out.get(key, 0) + net
    return out


class KotakNeo:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.client = None
        self.logged_in = False
        self.last_error = ""
        self._data_client = None
        self._data_key = None
        self._sym_cache = {}

        self._feed_thread = None
        self._feed_stop = None
        self._feed_name = None
        self.feed_status = "OFF"
        self.feed_error = ""
        self.latest_index_price = None
        self.latest_index_time = None
        self.latest_index_ts = None  # time.time() of the last index tick (staleness checks)

        # Bounded in-memory profiling; no per-tick disk writes.
        self._profile_lock = threading.Lock()
        self._profile_samples = {
            "ws_tick_handler_ms": deque(maxlen=500),
            "ws_tick_interval_ms": deque(maxlen=500),
            "ltp_ms": deque(maxlen=500),
            "order_submit_ms": deque(maxlen=500),
            "order_confirm_ms": deque(maxlen=500),
            "cancel_ms": deque(maxlen=500),
        }
        self._profile_last_ws_tick = None

    def _profile_add(self, name: str, duration_ms: float):
        with self._profile_lock:
            samples = self._profile_samples.get(name)
            if samples is not None:
                samples.append(float(duration_ms))

    def _profile_record(self, name: str, started: float):
        self._profile_add(name, (time.perf_counter() - started) * 1000.0)

    def profile_snapshot(self) -> dict:
        with self._profile_lock:
            snapshots = {name: list(values) for name, values in self._profile_samples.items()}

        result = {}
        for name, values in snapshots.items():
            if not values:
                result[name] = {
                    "count": 0, "last_ms": None, "p50_ms": None,
                    "p95_ms": None, "p99_ms": None, "max_ms": None,
                }
                continue
            ordered = sorted(values)

            def percentile(p):
                index = min(len(ordered) - 1, max(0, math.ceil(p * len(ordered)) - 1))
                return round(ordered[index], 3)

            result[name] = {
                "count": len(values),
                "last_ms": round(values[-1], 3),
                "p50_ms": percentile(0.50),
                "p95_ms": percentile(0.95),
                "p99_ms": percentile(0.99),
                "max_ms": round(ordered[-1], 3),
            }
        return result

    # ---------- authenticated live index feed ----------
    def start_index_feed(self, name: str):
        """Start Kotak's authenticated SFeed index stream in a background thread."""
        if not (self.client and self.logged_in):
            self.feed_status = "LOGIN REQUIRED"
            return
        if self._feed_thread and self._feed_thread.is_alive() and self._feed_name == name:
            return
        self.stop_index_feed()
        import asyncio
        stop_event = threading.Event()
        self._feed_stop = stop_event
        self._feed_name = name
        self.feed_status = "CONNECTING"
        self.feed_error = ""

        def worker():
            async def consume():
                from neo_api_client.websocket.feed import WsToken
                while not stop_event.is_set():
                    try:
                        async with self.client.create_websocket() as ws:
                            await ws.subscribe_index([WsToken("nse_cm", name)])
                            self.feed_status = "CONNECTED"
                            self.feed_error = ""
                            async for message in ws:
                                if stop_event.is_set():
                                    break
                                tick_started = time.perf_counter()
                                value = (message.get("last_traded_price") if isinstance(message, dict)
                                         else getattr(message, "last_traded_price", None))
                                if value not in (None, ""):
                                    self.latest_index_price = float(value)
                                    self.latest_index_ts = time.time()
                                    self.latest_index_time = dt.datetime.now(
                                        dt.timezone(dt.timedelta(hours=5, minutes=30))
                                    ).strftime("%H:%M:%S")
                                    tick_now = time.perf_counter()
                                    self._profile_record("ws_tick_handler_ms", tick_started)
                                    with self._profile_lock:
                                        previous_tick = self._profile_last_ws_tick
                                        self._profile_last_ws_tick = tick_now
                                        if previous_tick is not None:
                                            self._profile_samples["ws_tick_interval_ms"].append(
                                                (tick_now - previous_tick) * 1000.0
                                            )
                    except Exception as exc:  # noqa: BLE001
                        if not stop_event.is_set():
                            self.feed_error = str(exc)
                            self.feed_status = "RECONNECTING"
                            log.warning("Kotak index feed error: %s", exc)
                    if not stop_event.is_set():
                        await asyncio.sleep(2)
                self.feed_status = "OFF"

            try:
                asyncio.run(consume())
            except Exception as exc:  # noqa: BLE001
                self.feed_error = str(exc)
                self.feed_status = "ERROR"
                log.exception("Kotak index feed stopped")

        self._feed_thread = threading.Thread(target=worker, name="kotak-index-feed", daemon=True)
        self._feed_thread.start()

    def stop_index_feed(self):
        if self._feed_stop:
            self._feed_stop.set()
        if self._feed_thread and self._feed_thread.is_alive():
            self._feed_thread.join(timeout=1)
        self._feed_thread = None
        self._feed_name = None
        self.feed_status = "OFF"

    def index_quote(self):
        if self.latest_index_price is None:
            return None
        return {"price": self.latest_index_price, "time": self.latest_index_time,
                "ts": self.latest_index_ts, "status": self.feed_status, "error": self.feed_error}

    # ---------- market data (needs only consumer key, no TOTP) ----------
    def data_client(self):
        key = self.cfg.get("consumer_key", "")
        if not key:
            raise RuntimeError("KOTAK_CONSUMER_KEY not set (save it in the dashboard)")
        if self.client and self.logged_in:
            return self.client
        if self._data_client is None or self._data_key != key:
            from neo_api_client import NeoAPI
            self._data_client = NeoAPI(environment=self.cfg.get("environment", "prod"), access_token=None,
                                       neo_fin_key=None, consumer_key=key)
            self._data_key = key
        return self._data_client

    def index_ltp(self, name: str) -> float | None:
        resp = self.data_client().quotes(instrument_tokens=[{"instrument_token": name, "exchange_segment": "nse_cm"}],
                                         quote_type="ltp")
        rows = _rows(resp) or ([resp] if isinstance(resp, dict) else [])
        for r in rows:
            v = _first(r, "ltp", "iv", "lp")
            if v not in (None, ""):
                return float(v)
        raise RuntimeError(f"Kotak quote failed for {name}: {str(resp)[:200]}")

    KOTAK_INTERVAL = {"1m": ("1min", 5), "5m": ("5min", 20), "15m": ("15min", 45),
                      "30m": ("30min", 80), "60m": ("60min", 80), "1d": ("D", 170)}

    def candles(self, und: dict, interval: str):
        """Index OHLC candles from Kotak historical API -> DataFrame(open, high, low, close) in IST."""
        import pandas as pd
        kint, days = self.KOTAK_INTERVAL.get(interval, ("5min", 20))
        today = dt.date.today()
        frm, to = (today - dt.timedelta(days=days)).isoformat(), today.isoformat()
        cached = self._sym_cache.get(und["kotak"])
        candidates = [f"nse_cm|{token}" for token in und.get("ktok", [])]
        candidates.append(f"nse_cm|{und['kotak']}")
        # Try the cached symbol first, but retain alternatives in case the
        # broker's instrument master or cached mapping has changed.
        cands = ([cached] if cached else []) + [s for s in candidates if s != cached]
        last = None

        for sym in cands:
            try:
                resp = self.data_client().historical_data(
                    neosymbol=sym, interval=kint, from_date=frm, to_date=to
                )
                if not isinstance(resp, dict):
                    raise RuntimeError(f"Unexpected historical-data response: {type(resp).__name__}")

                status = str(_first(resp, "status", "stat", default="")).strip().lower()
                if status in ("error", "failed", "failure", "not_ok"):
                    fault = resp.get("fault") if isinstance(resp.get("fault"), dict) else {}
                    detail = _first(fault, "message", "code", default=None) or _first(
                        resp, "message", "emsg", "error", default="unsuccessful response"
                    )
                    raise RuntimeError(f"Kotak API {status}: {detail}")

                data = resp.get("data")
                rows = data.get("candles") if isinstance(data, dict) else None
                if not isinstance(rows, list) or not rows:
                    last = resp
                    continue

                parsed = [
                    row[:5] for row in rows
                    if isinstance(row, (list, tuple)) and len(row) >= 5
                ]
                if not parsed:
                    last = {"message": "Historical response contained no valid OHLC rows"}
                    continue

                df = pd.DataFrame(
                    parsed, columns=["t", "open", "high", "low", "close"]
                )
                timestamps = pd.to_datetime(df.pop("t"), utc=True, errors="coerce")
                df.index = timestamps.dt.tz_convert("Asia/Kolkata")
                df = df.apply(pd.to_numeric, errors="coerce")
                df = df[~df.index.isna()].dropna().sort_index()
                df = df[~df.index.duplicated(keep="last")]

                if df.empty:
                    last = {"message": "Kotak returned no valid numeric OHLC candles"}
                    continue
                if (df["high"] < df["low"]).any() or (df[["open", "high", "low", "close"]] <= 0).any().any():
                    raise RuntimeError("Kotak returned invalid OHLC prices")

                self._sym_cache[und["kotak"]] = sym
                return df

            except Exception as exc:  # noqa: BLE001
                last = str(exc)
                log.warning("Kotak historical candles failed for %s: %s", sym, exc)

        raise RuntimeError(
            f"Kotak candles failed for {und['kotak']} ({kint}, {frm} to {to}): "
            f"{str(last)[:300]}"
        )

    # ---------- auth ----------
    def login(self, totp: str = "") -> dict:
        try:
            from neo_api_client import NeoAPI
        except ImportError:
            return self._fail("Kotak SDK not installed. Run: pip install kotakneoapi")
        c = self.cfg
        if not (c["consumer_key"] and c["mobile_number"] and c["ucc"] and c["mpin"]):
            return self._fail("Fill KOTAK_CONSUMER_KEY, KOTAK_MOBILE_NUMBER, KOTAK_UCC, KOTAK_MPIN in .env")
        if not totp and c.get("totp_secret"):
            import pyotp
            totp = pyotp.TOTP(c["totp_secret"]).now()
        if not totp:
            return self._fail("Enter the 6-digit TOTP from your authenticator app")
        try:
            self.client = NeoAPI(environment=c["environment"], access_token=None,
                                 neo_fin_key=None, consumer_key=c["consumer_key"])
            r1 = self.client.totp_login(mobile_number=c["mobile_number"], ucc=c["ucc"], totp=totp)
            if isinstance(r1, dict) and r1.get("error"):
                return self._fail(f"TOTP login failed: {r1['error']}")
            r2 = self.client.totp_validate(mpin=c["mpin"])
            if isinstance(r2, dict) and r2.get("error"):
                return self._fail(f"MPIN validate failed: {r2['error']}")
            self.logged_in = True
            self.last_error = ""
            log.info("Kotak Neo login OK")
            return {"ok": True, "message": "Kotak Neo session active"}
        except Exception as e:  # noqa: BLE001
            return self._fail(f"Login error: {e}")

    def logout(self):
        self.stop_index_feed()
        try:
            if self.client:
                self.client.logout()
        except Exception:  # noqa: BLE001
            pass
        self.logged_in = False

    def _fail(self, msg):
        self.logged_in = False if "login" in msg.lower() or "fill" in msg.lower() else self.logged_in
        self.last_error = msg
        log.error(msg)
        return {"ok": False, "message": msg}

    def _need(self):
        if not (self.client and self.logged_in):
            raise RuntimeError("Kotak Neo not logged in")

    # ---------- instruments ----------
    def find_option(self, underlying: str, strike: int, opt_type: str, expiry: str = "",
                    min_days: int = 0, today=None) -> dict:
        """Return {trading_symbol, token, lot_size, expiry, expiry_date, dte} for the option.

        Picks the nearest expiry that is at least `min_days` away (default 0 = nearest; the engine
        passes 1 so expiry-day 0DTE contracts are skipped). Never guesses: if expiry dates cannot be
        read from the scrip data it raises instead of picking an arbitrary row.
        """
        self._need()
        resp = self.client.search_scrip(exchange_segment="nse_fo", symbol=underlying,
                                        expiry=expiry or "", option_type=opt_type,
                                        strike_price=str(strike))
        rows = _rows(resp)
        if not rows:
            raise RuntimeError(f"No option found for {underlying} {strike} {opt_type} {expiry}: {str(resp)[:300]}")

        today = today or dt.datetime.now(IST).date()
        pinned = parse_expiry(expiry) if expiry else None

        # keep only exact underlying (search may also return e.g. NIFTYNXT50)
        exact = [r for r in rows if str(_first(r, "pSymbolName", "pSymbol_name", "symbol", default=underlying)).upper() == underlying.upper()]
        cands = []
        for r in (exact or rows):
            d = parse_expiry(_first(r, "pExpiryDate", "expiry", default=""))
            cands.append((d if d is not None else pinned, r))
        dated = [(d, r) for d, r in cands if d is not None]
        if not dated:
            raise ExpiryRuleError(
                "Cannot read expiry dates from the Kotak scrip data. Set 'Expiry' in settings (DDMMMYYYY) "
                "so the bot never guesses an expiry.")
        ok = [(d, r) for d, r in dated if (d - today).days >= max(0, int(min_days))]
        if not ok:
            nearest = min(d for d, _ in dated)
            raise ExpiryRuleError(
                f"No {underlying} expiry at least {min_days} day(s) away (nearest {nearest.isoformat()}).")
        d, r = min(ok, key=lambda x: x[0])
        return {
            "trading_symbol": _first(r, "pTrdSymbol", "trading_symbol", "pTrdSymbolName"),
            "token": str(_first(r, "pSymbol", "instrument_token", "tok", default="")),
            "lot_size": int(float(_first(r, "lLotSize", "iLotSize", "lot_size", default=0) or 0)),
            "expiry": _first(r, "pExpiryDate", "expiry", default=""),
            "expiry_date": d.isoformat(),
            "dte": (d - today).days,
        }

    def ltp(self, token: str, segment: str = "nse_fo") -> float | None:
        started = time.perf_counter()
        try:
            return self._ltp_impl(token, segment)
        finally:
            self._profile_record("ltp_ms", started)

    def _ltp_impl(self, token: str, segment: str = "nse_fo") -> float | None:
        self._need()
        try:
            resp = self.client.quotes(instrument_tokens=[{"instrument_token": token, "exchange_segment": segment}],
                                      quote_type="ltp")
            rows = _rows(resp) or ([resp] if isinstance(resp, dict) else [])
            for r in rows:
                v = _first(r, "ltp", "ltP", "last_traded_price", "lp")
                if v is not None:
                    return float(v)
        except Exception as e:  # noqa: BLE001
            log.warning("LTP error: %s", e)
        return None


    # ---------- read-only account views ----------
    @staticmethod
    def _empty_ok(exc: Exception) -> bool:
        """Kotak answers an empty book with an error-shaped response."""
        text = str(exc).lower()
        return "no data" in text or "no record" in text or "no position" in text

    def positions(self) -> list:
        """Raw position-book rows (read-only). Empty list when there are none."""
        self._need()
        try:
            return _rows(self.client.positions())
        except RuntimeError as exc:
            if self._empty_ok(exc):
                return []
            raise

    def orders(self) -> list:
        """Raw order-book rows (read-only). Empty list when there are none."""
        self._need()
        try:
            return _rows(self.client.order_report())
        except RuntimeError as exc:
            if self._empty_ok(exc):
                return []
            raise

    # ---------- orders ----------
    def place(self, trading_symbol: str, qty: int, side: str, price: float | None = None, tag="vmadx2") -> dict:
        started = time.perf_counter()
        try:
            return self._place_impl(trading_symbol, qty, side, price, tag)
        finally:
            self._profile_record("order_submit_ms", started)

    def _place_impl(self, trading_symbol: str, qty: int, side: str, price: float | None = None, tag="vmadx2") -> dict:
        """side = 'B' or 'S'. MIS intraday LIMIT order on nse_fo (SEBI: no market orders for retail algos)."""
        self._need()
        if not (price and price > 0):
            raise RuntimeError("Limit price required - market orders are not allowed for retail algo trading")
        resp = self.client.place_order(
            exchange_segment="nse_fo", product="MIS",
            price=f"{price:.2f}",
            order_type="L",
            quantity=str(int(qty)), validity="DAY", trading_symbol=trading_symbol,
            transaction_type=side, amo="NO", disclosed_quantity="0", trigger_price="0", tag=tag,
        )
        log.info("place_order %s %s x%s @ %s -> %s", side, trading_symbol, qty, price, resp)
        order_no = _first(resp if isinstance(resp, dict) else {}, "nOrdNo", "order_id", "orderId")
        if not order_no:
            raise RuntimeError(f"Order rejected/unknown response: {str(resp)[:300]}")
        return {"order_no": str(order_no), "raw": resp}

    def cancel(self, order_no: str) -> dict:
        started = time.perf_counter()
        try:
            return self._cancel_impl(order_no)
        finally:
            self._profile_record("cancel_ms", started)

    def _cancel_impl(self, order_no: str) -> dict:
        self._need()
        resp = self.client.cancel_order(order_id=str(order_no))
        log.info("cancel_order %s -> %s", order_no, resp)
        return resp if isinstance(resp, dict) else {"raw": resp}

    def order_status(self, order_no: str, wait_seconds: float = 6.0) -> dict:
        started = time.perf_counter()
        try:
            return self._order_status_impl(order_no, wait_seconds)
        finally:
            self._profile_record("order_confirm_ms", started)

    def _order_status_impl(self, order_no: str, wait_seconds: float = 6.0) -> dict:
        """Poll Kotak order book and return status, fill quantity and average price."""
        self._need()
        deadline = time.time() + wait_seconds
        last = {
            "status": "unknown",
            "avg_price": None,
            "reason": "",
            "quantity": None,
            "filled_quantity": None,
            "unfilled_quantity": None,
        }

        while time.time() < deadline:
            try:
                for row in _rows(self.client.order_report()):
                    if str(_first(row, "nOrdNo", "order_id", default="")) != str(order_no):
                        continue

                    status = str(_first(
                        row, "ordSt", "status", default="unknown"
                    )).strip().lower()

                    def number(*keys):
                        value = _first(row, *keys)
                        try:
                            return int(float(value)) if value not in (None, "") else None
                        except (TypeError, ValueError):
                            return None

                    avg = _first(row, "avgPrc", "avg_price")

                    last = {
                        "status": status,
                        "avg_price": float(avg) if avg not in (None, "") else None,
                        "reason": _first(row, "rejRsn", "rejection_reason", default=""),
                        "quantity": number("qty", "quantity", "orderQty"),
                        "filled_quantity": number("fldQty", "filled_quantity", "filledQty"),
                        "unfilled_quantity": number("unFldSz", "unfilled_quantity", "unfilledQty"),
                    }

                    if status in ("complete", "completed", "traded", "rejected", "cancelled"):
                        return last

            except Exception as e:
                log.warning("order_report error: %s", e)

            time.sleep(1.0)

        return last