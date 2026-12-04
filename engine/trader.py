"""Auto-trading engine: candles -> ADX signal -> CE/PE buy -> ATR trailing stop -> exit."""
import csv
import datetime as dt
import logging
import math
import os
import threading
import time
from collections import deque

import config
from broker.kotak_neo import KotakNeo
from broker.paper import PaperBroker
from data.market_data import closed_only, get_candles
from strategy.adx_strategy import evaluate, stop_hit, update_trailing_stop

log = logging.getLogger("engine")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
TRADES_CSV = os.path.join("logs", "trades.csv")


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def hhmm(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


class Trader:
    def __init__(self):
        self.lock = threading.RLock()
        self.settings = dict(config.DEFAULT_SETTINGS)
        self.kotak = KotakNeo(config.KOTAK)
        self.paper = PaperBroker()
        self.live = False
        self.running = False
        self.thread = None
        self.position = None
        self.trades = []
        self.events = deque(maxlen=200)
        self.last_eval = {}
        self.chart = []
        self.last_candle = None
        self.day = now_ist().date()
        self.day_trades = 0

        # Separate realised P&L by execution mode
        self.paper_day_pnl = 0.0
        self.live_day_pnl = 0.0

        # Legacy compatibility: mirrors the active mode's daily P&L
        self.day_pnl = 0.0

        self.paper_trades = []
        self.live_trades = []

        self.halted_reason = ""
        self.last_error = ""
        self.last_tick = None
        self.data_source = "-"
        self.data_note = ""
        self.spot = None
        self.spot_time = None
        self._spot_ts = 0.0
        self._last_data_refresh = 0.0
        self._premium_quote_ts = 0.0

        # Bounded in-memory profiling; no per-tick disk writes.
        self._profile_lock = threading.Lock()
        self._profile_samples = {
            "adx_refresh_ms": deque(maxlen=500),
            "execute_total_ms": deque(maxlen=500),
        }

    def _profile_record(self, name: str, started: float):
        duration_ms = (time.perf_counter() - started) * 1000.0
        with self._profile_lock:
            samples = self._profile_samples.get(name)
            if samples is not None:
                samples.append(duration_ms)

    def _profile_snapshot(self) -> dict:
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

    # ---------------- helpers ----------------
    def event(self, msg: str, level: str = "info"):
        t = now_ist().strftime("%H:%M:%S")
        self.events.appendleft({"t": t, "level": level, "msg": msg})
        getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(msg)

    def broker(self):
        return self.kotak if self.live else self.paper

    def market_open(self, t: dt.datetime) -> bool:
        return t.weekday() < 5 and dt.time(9, 15) <= t.time() <= dt.time(15, 30)

    def reset_day_if_needed(self):
        d = now_ist().date()
        if d != self.day:
            self.day = d
            self.day_trades = 0
            self.paper_day_pnl = 0.0
            self.live_day_pnl = 0.0
            self.day_pnl = 0.0
            self.halted_reason = ""
            self.event("New trading day: counters reset")
    # ---------------- controls ----------------
    def start(self):
        with self.lock:
            if self.running:
                return
            self.running = True
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()
            self.event(f"Bot STARTED in {'LIVE' if self.live else 'PAPER'} mode")

    def stop(self):
        with self.lock:
            self.running = False
            self.event("Bot STOPPED (open position, if any, is still held - use Square Off)")

    def set_live(self, on: bool) -> dict:
        with self.lock:
            if on:
                if not config.ALLOW_LIVE:
                    return {"ok": False, "message": "Set ALLOW_LIVE=true in .env and restart to allow live orders"}
                if not self.kotak.logged_in:
                    return {"ok": False, "message": "Login to Kotak Neo first"}
                if self.position:
                    return {"ok": False, "message": "Close the paper position before switching to LIVE"}
            elif self.position and self.live:
                return {"ok": False, "message": "Square off the LIVE position before switching to paper"}
            self.live = on
            self.event(f"Mode switched to {'LIVE - REAL ORDERS' if on else 'PAPER'}", "warn" if on else "info")
            return {"ok": True, "message": "LIVE enabled" if on else "Paper mode"}

    def update_settings(self, new: dict):
        with self.lock:
            for k, v in new.items():
                if k not in self.settings:
                    continue
                cur = self.settings[k]
                if isinstance(cur, bool):
                    v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
                elif isinstance(cur, int):
                    v = int(float(v))
                elif isinstance(cur, float):
                    v = float(v)
                else:
                    v = str(v).strip()
                self.settings[k] = v
            if "underlying" in new and "lot_size" not in new:
                self.settings["lot_size"] = config.UNDERLYINGS[self.settings["underlying"]]["lot"]
            self.last_candle = None
            self._last_data_refresh = 0.0
            if self.kotak.logged_in:
                self.start_market_feed()
            self.event("Settings updated")

    # ---------------- main loop ----------------
    def _loop(self):
        # Monitor state every second. Historical candles are fetched only at the
        # configured poll interval; never hammer the historical REST endpoint.
        while self.running:
            try:
                interval = max(1, int(self.settings["poll_seconds"]))
                refresh = (not self.last_eval or
                           time.monotonic() - self._last_data_refresh >= interval)
                self.tick(refresh_data=refresh)
                if refresh:
                    self._last_data_refresh = time.monotonic()
                self.last_error = ""
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                self.event(f"Loop error: {e}", "error")
            time.sleep(1)

    def _candles(self):
        s = self.settings
        und = config.UNDERLYINGS[s["underlying"]]
        if s["data_source"].upper() == "KOTAK":
            try:
                df = self.kotak.candles(und, s["timeframe"])
                self.data_source, self.data_note = "KOTAK", ""
                return df
            except Exception as e:  # noqa: BLE001
                self.data_source = "KOTAK ERROR"
                self.data_note = f"Kotak candle feed unavailable; Yahoo fallback disabled: {e}"
                log.error(self.data_note)
                raise RuntimeError(self.data_note) from e

        df = get_candles(und["yf"], s["timeframe"])
        self.data_source = "YAHOO (delayed)"
        self.data_note = "Yahoo selected explicitly; data may be delayed."
        return df

    def start_market_feed(self):
        """Subscribe to the selected index after a successful Kotak login."""
        name = config.UNDERLYINGS[self.settings["underlying"]]["kotak"]
        self.kotak.start_index_feed(name)

    def update_spot(self, force: bool = False):
        """Prefer the WebSocket tick; use throttled REST quotes only as fallback."""
        quote = self.kotak.index_quote()
        if quote and self.kotak._feed_name == config.UNDERLYINGS[self.settings["underlying"]]["kotak"]:
            self.spot, self.spot_time = quote["price"], quote["time"]
            return
        if not force and time.time() - self._spot_ts < 3:
            return
        self._spot_ts = time.time()
        if not self.kotak.cfg.get("consumer_key"):
            return
        try:
            self.spot = self.kotak.index_ltp(config.UNDERLYINGS[self.settings["underlying"]]["kotak"])
            self.spot_time = now_ist().strftime("%H:%M:%S")
        except Exception as e:  # noqa: BLE001
            self.data_note = f"Live quote failed: {e}"

    def refresh_data(self):
        started = time.perf_counter()
        try:
            return self._refresh_data_impl()
        finally:
            self._profile_record("adx_refresh_ms", started)

    def _refresh_data_impl(self):
        s = self.settings
        df = closed_only(self._candles(), s["timeframe"])
        self.update_spot(force=True)
        ev = evaluate(df, s)
        ind = ev.pop("indicators")
        tail = ind.tail(150)
        self.chart = [
            {"t": str(i), "o": round(r.open, 2), "h": round(r.high, 2), "l": round(r.low, 2), "c": round(r.close, 2),
             "adx": None if r.ADX != r.ADX else round(r.ADX, 2),
             "pdi": None if r.PLUS_DI != r.PLUS_DI else round(r.PLUS_DI, 2),
             "mdi": None if r.MINUS_DI != r.MINUS_DI else round(r.MINUS_DI, 2)}
            for i, r in tail.iterrows()
        ]
        self.last_eval = ev
        return ev

    def tick(self, refresh_data: bool = True):
        with self.lock:
            self.reset_day_if_needed()
            t = now_ist()
            self.last_tick = t.strftime("%H:%M:%S")
            s = self.settings
            if self.kotak.logged_in:
                self.start_market_feed()
            ev = self.refresh_data() if refresh_data else self.last_eval
            if not ev:
                return
            self.update_spot()
            # Use the streaming underlying price for position display/P&L estimates.
            if self.spot is not None:
                ev = dict(ev)
                ev["price"] = self.spot
            new_candle = refresh_data and ev.get("time") != self.last_candle
            self.last_candle = ev.get("time")

            if self.position:
                self._mark_to_market(ev)
                if t.time() >= hhmm(s["square_off_time"]):
                    return self.exit_position("Time square-off")
                if new_candle and ev.get("atr"):
                    pos = self.position
                    if stop_hit(pos, ev["high"], ev["low"]):
                        return self.exit_position(f"Stop hit @ {pos['stop']:.2f}")
                    if s["exit_on_di_reverse"] and (
                        (pos["side"] == "CE" and not ev["bull_trend"]) or (pos["side"] == "PE" and ev["bull_trend"])):
                        return self.exit_position("Opposite DI crossover")
                    update_trailing_stop(pos, ev["high"], ev["low"], ev["atr"], s)
                return

            if not new_candle:
                return
            if not ev.get("signal"):
                self.event(f"ADX no entry: {ev.get('reason') or 'strategy returned no signal'}")
                return
            if not self.market_open(t):
                return self.event(f"{ev['signal']} signal ignored: market closed")
            if not (hhmm(s["trade_start"]) <= t.time() <= hhmm(s["no_new_entry_after"])):
                return self.event(f"{ev['signal']} signal ignored: outside entry window")
            if self.day_trades >= int(s["max_trades_per_day"]):
                self.halted_reason = "Max trades per day reached"
                return self.event(f"{ev['signal']} signal ignored: {self.halted_reason}", "warn")

            active_day_pnl = self.live_day_pnl if self.live else self.paper_day_pnl
            self.day_pnl = active_day_pnl

            if active_day_pnl <= -abs(float(s["max_daily_loss"])):
                self.halted_reason = "Max daily loss reached"
                return self.event(f"{ev['signal']} signal ignored: {self.halted_reason}", "warn")

            self.enter_position(ev)

    # ---------------- orders ----------------

    def _execute(self, b, symbol: str, token, qty: int, side: str, widen: float = 1.0) -> dict:
        started = time.perf_counter()
        try:
            return self._execute_impl(b, symbol, token, qty, side, widen)
        finally:
            self._profile_record("execute_total_ms", started)

    def _execute_impl(self, b, symbol: str, token, qty: int, side: str, widen: float = 1.0) -> dict:
        """Execute one order and accept only explicitly confirmed fills."""
        qty = int(qty)
        side = str(side).upper()

        if qty <= 0:
            raise ValueError("Order quantity must be positive")
        if side not in ("B", "S"):
            raise ValueError("Order side must be B or S")

        s = self.settings
        live = b is self.kotak

        ltp = None
        price = None

        if live:
            ltp = self.kotak.ltp(token) if token else None
            if not ltp or float(ltp) <= 0:
                raise RuntimeError(f"No valid live price for {symbol} - cannot set limit price")

            buf = min(float(s["limit_buffer_pct"]) * widen, 20.0) / 100.0
            raw = float(ltp) * (1 + buf) if side == "B" else float(ltp) * (1 - buf)
            price = (math.ceil(raw / 0.05) if side == "B" else math.floor(raw / 0.05)) * 0.05
            price = max(round(price, 2), 0.05)
        elif token and self.kotak.logged_in:
            # PAPER execution may use a live option quote for realistic simulated fills.
            # This is read-only market data; the order still goes only to PaperBroker.
            try:
                quote = self.kotak.ltp(token)
                if quote is not None and float(quote) > 0:
                    ltp = float(quote)
                    price = ltp
            except Exception as exc:  # noqa: BLE001
                self.event(f"PAPER premium quote unavailable for {symbol}: {exc}", "warn")

        order = b.place(symbol, qty, side, price)
        order_no = order.get("order_no")

        if not order_no:
            raise RuntimeError("Broker did not return an order number")

        def classify(status_data):
            status_data = status_data if isinstance(status_data, dict) else {}

            status = str(status_data.get("status") or "unknown").strip().lower()
            filled = status_data.get("filled_quantity")
            unfilled = status_data.get("unfilled_quantity")
            reported_qty = status_data.get("quantity")

            try:
                filled = int(filled) if filled is not None else None
                unfilled = int(unfilled) if unfilled is not None else None
                reported_qty = int(reported_qty) if reported_qty is not None else None
            except (TypeError, ValueError):
                filled = None

            terminal = status in (
                "complete", "completed", "traded", "rejected", "cancelled"
            )

            if filled is None or filled < 0 or filled > qty:
                state = "unknown"
            elif status in ("complete", "completed", "traded") and filled == qty:
                state = "filled"
            elif terminal and 0 < filled < qty:
                state = "partial"
            elif terminal and status in ("rejected", "cancelled") and filled == 0:
                state = "dead"
            else:
                state = "unknown"

            return {
                "order_no": str(order_no),
                "state": state,
                "status": status,
                "quantity": reported_qty if reported_qty is not None else qty,
                "filled_quantity": filled,
                "unfilled_quantity": unfilled,
                "avg_price": status_data.get("avg_price"),
                "ltp": ltp,
                "reason": status_data.get("reason", ""),
                "price": price,
                "terminal": terminal,
            }

        status_data = b.order_status(order_no, wait_seconds=10)
        result = classify(status_data)

        if result["state"] != "unknown":
            return result

        # An unresolved live order must be cancelled and checked again.
        # Never place another order while the original order may still be active.
        if live:
            try:
                b.cancel(order_no)
            except Exception as exc:
                self.event(f"Cancel failed for {order_no}: {exc}", "error")

            status_data = b.order_status(order_no, wait_seconds=6)
            result = classify(status_data)

        return result


    def _strike(self, spot: float, side: str) -> int:
        s = self.settings
        step = config.UNDERLYINGS[s["underlying"]]["step"]
        atm = int(round(spot / step) * step)
        off = int(s["strike_offset"]) * step
        return atm + off if side == "CE" else atm - off
    def enter_position(self, ev: dict):
        s = self.settings
        side = ev["signal"]
        strike = self._strike(ev["price"], side)
        lot_size = int(s["lot_size"])
        symbol, token = f"{s['underlying']} {strike} {side}", None

        if self.kotak.logged_in:
            try:
                opt = self.kotak.find_option(
                    s["underlying"], strike, side, s["expiry"]
                )
                symbol, token = opt["trading_symbol"], opt["token"]
                if opt["lot_size"] > 0:
                    lot_size = opt["lot_size"]
            except Exception as e:
                if self.live:
                    return self.event(
                        f"LIVE entry aborted, option lookup failed: {e}",
                        "error",
                    )
                self.event(
                    f"Option lookup failed (paper continues): {e}", "warn"
                )

        requested_qty = int(s["lots"]) * lot_size

        b = self.broker()
        try:
            r = self._execute(
                b, symbol, token, requested_qty, "B"
            )
        except Exception as e:
            return self.event(f"ENTRY ORDER FAILED: {e}", "error")

        state = r.get("state")

        if state == "dead":
            return self.event(
                f"Entry not filled ({r.get('status')} "
                f"{r.get('reason', '')}) - no position created",
                "error",
            )

        if state not in ("filled", "partial"):
            self.running = False
            return self.event(
                f"ENTRY STATUS UNRESOLVED: order {r.get('order_no')} "
                f"status={r.get('status')}. BOT STOPPED. "
                f"Verify the order and actual filled quantity in Kotak "
                f"before restarting.",
                "error",
            )

        try:
            filled_qty = int(r.get("filled_quantity"))
        except (TypeError, ValueError):
            filled_qty = 0

        if filled_qty <= 0 or filled_qty > requested_qty:
            self.running = False
            return self.event(
                f"INVALID ENTRY FILL QUANTITY for order "
                f"{r.get('order_no')}. BOT STOPPED. Verify broker order.",
                "error",
            )

        if state == "filled" and filled_qty != requested_qty:
            self.running = False
            return self.event(
                f"ENTRY FILL MISMATCH for order {r.get('order_no')}. "
                f"BOT STOPPED. Verify broker order.",
                "error",
            )

        if state == "partial" and filled_qty >= requested_qty:
            self.running = False
            return self.event(
                f"INVALID PARTIAL FILL for order {r.get('order_no')}. "
                f"BOT STOPPED. Verify broker order.",
                "error",
            )

        premium = r.get("avg_price")
        stop = ev["low"] if side == "CE" else ev["high"]

        self.position = {
            "side": side,
            "symbol": symbol,
            "token": token,
            "qty": filled_qty,
            "strike": strike,
            "entry_time": now_ist().strftime("%Y-%m-%d %H:%M:%S"),
            "entry_underlying": ev["price"],
            "entry_premium": premium,
            "stop": stop,
            "initial_stop": stop,
            "best_price": ev["price"],
            "tsl_active": False,
            "order_no": r["order_no"],
            "mode": "LIVE" if self.live else "PAPER",
            "ltp_underlying": ev["price"],
            "ltp_premium": premium,
            "pnl": 0.0,
        }

        self.day_trades += 1

        fill_label = "PARTIAL FILL" if state == "partial" else "FULL FILL"

        self.event(
            f"ENTRY {fill_label} {self.position['mode']}: "
            f"BUY {symbol} x{filled_qty} "
            f"(requested {requested_qty}) | "
            f"spot {ev['price']} | SL {stop:.2f} | {ev['reason']}",
            "warn" if self.live else "info",
        )
    def _mark_to_market(self, ev: dict):
        pos = self.position
        pos["ltp_underlying"] = ev["price"]

        is_live = pos.get("mode") == "LIVE"
        if is_live and not (pos.get("token") and self.kotak.logged_in):
            pos["ltp_premium"] = None
        elif (pos.get("token") and self.kotak.logged_in and
                time.time() - self._premium_quote_ts >= 3):
            self._premium_quote_ts = time.time()
            p = self.kotak.ltp(pos["token"])
            pos["ltp_premium"] = p if p is not None else None

        pnl = self._pnl(pos, pos.get("ltp_premium"), ev["price"])
        pos["pnl"] = round(pnl, 2) if pnl is not None else None

    def _pnl(self, pos, exit_premium, exit_underlying):
        entry_premium = pos.get("entry_premium")
        if entry_premium is not None and exit_premium is not None:
            return (exit_premium - entry_premium) * pos["qty"]

        # Never use the Paper delta estimate for a Live position.
        if pos.get("mode") == "LIVE":
            return None

        direction = 1 if pos["side"] == "CE" else -1
        return (exit_underlying - pos["entry_underlying"]) * direction * float(self.settings["paper_delta"]) * pos["qty"]

    def exit_position(self, reason: str) -> dict:
        with self.lock:
            pos = self.position
            if not pos:
                return {"ok": False, "message": "No open position"}
            live_pos = pos["mode"] == "LIVE"
            b = self.kotak if live_pos else self.paper
            r, filled = {"avg_price": None, "ltp": None}, False
            for attempt in range(3):
                try:  # limit at LTP-buffer; each retry widens the buffer (x2, x4)
                    r = self._execute(b, pos["symbol"], pos.get("token"), pos["qty"], "S", widen=2 ** attempt)
                except Exception as e:  # noqa: BLE001  (order never accepted -> safe to retry)
                    self.event(f"EXIT ORDER FAILED (attempt {attempt + 1}): {e}", "error")
                    time.sleep(1)
                    continue
                if r["state"] == "filled":
                    filled = True
                    break
                if r["state"] == "dead":
                    self.event(f"Exit attempt {attempt + 1} {r['status']}: {r['reason']} - retrying", "error")
                    continue
                break  # unknown/pending: never send a 2nd sell (avoids accidental short)
            if not filled:
                self.running = False
                if live_pos:
                    message = "LIVE exit not confirmed - bot stopped. Verify and square off manually in Kotak Neo."
                else:
                    message = "PAPER exit was not confirmed - bot stopped for safety."
                self.event(message, "error")
                return {"ok": False, "message": message}

            spot = self.last_eval.get("price", pos["ltp_underlying"])

            # Live realised P&L must use the broker's actual exit average price.
            exit_prem = r.get("avg_price")
            if not live_pos and exit_prem is None:
                exit_prem = r.get("ltp")
            if not live_pos and exit_prem is None:
                exit_prem = pos.get("ltp_premium")

            pnl_value = self._pnl(pos, exit_prem, spot)
            pnl = round(pnl_value, 2) if pnl_value is not None else None

            trade = {**{k: pos[k] for k in ("mode", "side", "symbol", "qty", "entry_time", "entry_underlying", "entry_premium")},
                     "exit_time": now_ist().strftime("%Y-%m-%d %H:%M:%S"), "exit_underlying": spot,
                     "exit_premium": exit_prem, "pnl": pnl, "reason": reason}
            self.trades.insert(0, trade)

            if live_pos:
                self.live_trades.insert(0, trade)
                if pnl is not None:
                    self.live_day_pnl += pnl
                self.day_pnl = self.live_day_pnl
            else:
                self.paper_trades.insert(0, trade)
                if pnl is not None:
                    self.paper_day_pnl += pnl
                self.day_pnl = self.paper_day_pnl

            self.position = None
            self._save_trade(trade)
            pnl_text = f"{pnl:+.2f}" if pnl is not None else "unavailable (broker fill price missing)"
            self.event(f"EXIT {trade['mode']}: SELL {trade['symbol']} | {reason} | P&L {pnl_text}",
                       "warn" if live_pos else "info")
            return {"ok": True, "message": f"Exited: {reason}"}

    def _save_trade(self, trade: dict):
        os.makedirs("logs", exist_ok=True)
        new = not os.path.exists(TRADES_CSV)
        with open(TRADES_CSV, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(trade.keys()))
            if new:
                w.writeheader()
            w.writerow(trade)

    # ---------------- status ----------------
    def status(self) -> dict:
        with self.lock:
            return {
                "running": self.running, "live": self.live, "execution_mode": "LIVE" if self.live else "PAPER",
                "allow_live": config.ALLOW_LIVE,
                "kotak_logged_in": self.kotak.logged_in, "kotak_error": self.kotak.last_error,
                "settings": self.settings, "underlyings": list(config.UNDERLYINGS.keys()),
                "signal": self.last_eval, "position": self.position, "trades": self.trades[:50],
                "paper_trades": self.paper_trades[:50], "live_trades": self.live_trades[:50],
                "events": list(self.events)[:80], "day_trades": self.day_trades,
                "day_pnl": round(self.day_pnl, 2),
                "paper_day_pnl": round(self.paper_day_pnl, 2),
                "live_day_pnl": round(self.live_day_pnl, 2),
                "combined_day_pnl": round(self.paper_day_pnl + self.live_day_pnl, 2),
                "halted_reason": self.halted_reason,
                "last_error": self.last_error, "last_tick": self.last_tick,
                "market_open": self.market_open(now_ist()), "data_source": self.data_source,
                "data_note": self.data_note, "spot": self.spot, "spot_time": self.spot_time,
                "feed_status": self.kotak.feed_status, "feed_error": self.kotak.feed_error,
                "profiling": {
                    "engine": self._profile_snapshot(),
                    "kotak": self.kotak.profile_snapshot(),
                },
                "version": config.APP_VERSION, "server_time": now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
            }
