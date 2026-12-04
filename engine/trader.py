"""Auto-trading engine: candles -> ADX signal -> CE/PE buy -> ATR trailing stop -> exit."""
import csv
import datetime as dt
import logging
import math
import os
import threading
import time
from collections import deque

import pandas as pd

import config
import engine.state as state_store
from broker.kotak_neo import ExpiryRuleError, KotakNeo, net_positions
from engine.sizing import compute_lots
from broker.paper import PaperBroker
from data.market_data import MINUTES, closed_only, get_candles
from strategy.adx_strategy import evaluate, get_gap_aware_exit_price, stop_hit, update_trailing_stop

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
        self.spot_obs_ts = 0.0   # wall-clock time of the last REAL price observation
        self._premium_cache = (None, None)
        self._spot_ts = 0.0
        self._last_data_refresh = 0.0
        self._premium_quote_ts = 0.0

        # Safety state. Any of these blocks NEW entries; manual_intervention also
        # stops the bot from sending any further orders until acknowledged.
        self.manual_intervention = ""
        self.entries_paused = ""
        self.pnl_unknown = False
        self.reconcile_status = {"status": "NOT_RUN", "detail": "", "at": None}
        self._last_reconcile = 0.0
        self._status_cache = None

        # Bounded in-memory profiling; no per-tick disk writes.
        self._profile_lock = threading.Lock()
        self._profile_samples = {
            "adx_refresh_ms": deque(maxlen=500),
            "execute_total_ms": deque(maxlen=500),
        }
        self._restore_state()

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

    # ---------------- durable state ----------------
    def _snapshot(self) -> dict:
        return {
            "day": self.day.isoformat(),
            "day_trades": self.day_trades,
            "paper_day_pnl": self.paper_day_pnl,
            "live_day_pnl": self.live_day_pnl,
            "halted_reason": self.halted_reason,
            "entries_paused": self.entries_paused,
            "manual_intervention": self.manual_intervention,
            "pnl_unknown": self.pnl_unknown,
            "position": self.position,
            "settings": self.settings,
        }

    def _persist(self):
        """Save state atomically. Never raises: trading logic must not die on disk errors."""
        try:
            state_store.save(self._snapshot())
        except Exception as exc:  # noqa: BLE001
            log.error("State save failed: %s", exc)
            try:
                self.event(f"STATE SAVE FAILED: {exc} - restart recovery is NOT protected", "error")
            except Exception:  # noqa: BLE001
                pass

    def _restore_state(self):
        data = state_store.load()
        if data is None:
            return
        if data.get("_corrupt"):
            self.manual_intervention = (
                "State file was unreadable and was quarantined. Verify open positions "
                "in the Kotak app, then acknowledge before trading."
            )
            self.event(self.manual_intervention, "error")
            return

        same_day = data.get("day") == self.day.isoformat()
        if same_day:
            self.day_trades = int(data.get("day_trades") or 0)
            self.paper_day_pnl = float(data.get("paper_day_pnl") or 0.0)
            self.live_day_pnl = float(data.get("live_day_pnl") or 0.0)
            self.day_pnl = self.paper_day_pnl
            self.halted_reason = str(data.get("halted_reason") or "")
            self.pnl_unknown = bool(data.get("pnl_unknown"))
        # These flags survive restarts until a human acknowledges them.
        self.entries_paused = str(data.get("entries_paused") or "")
        self.manual_intervention = str(data.get("manual_intervention") or "")

        saved = data.get("settings")
        if isinstance(saved, dict):
            for key, default in config.DEFAULT_SETTINGS.items():
                if key not in saved:
                    continue
                value = saved[key]
                if isinstance(default, bool):
                    ok = isinstance(value, bool)
                elif isinstance(default, int):
                    ok = isinstance(value, int) and not isinstance(value, bool)
                elif isinstance(default, float):
                    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
                    value = float(value) if ok else value
                else:
                    ok = isinstance(value, str)
                if key == "underlying" and value not in config.UNDERLYINGS:
                    ok = False
                if ok:
                    self.settings[key] = value

        pos = data.get("position")
        if isinstance(pos, dict) and pos.get("symbol") and int(pos.get("qty") or 0) > 0:
            pos["restored"] = True
            self.position = pos
            self.event(
                f"RESTORED open {pos.get('mode')} position {pos.get('symbol')} x{pos.get('qty')} "
                f"from disk. Bot is STOPPED and DISARMED; log in, check reconciliation, then Start "
                f"(stops and 15:15 square-off apply once started).",
                "warn",
            )
            if not same_day and not self.entries_paused:
                self.entries_paused = "Position from a previous day was restored - verify with broker"

    # ---------------- broker reconciliation (read-only) ----------------
    def reconcile(self, reason: str = "") -> dict:
        """Compare the bot's position with the broker's position book. Never sends orders.

        A mismatch or an unreadable broker state pauses NEW entries (when LIVE is
        relevant) and raises an alert. It never auto-liquidates anything.
        """
        pos = self.position
        local = {}
        if pos and pos.get("mode") == "LIVE":
            local[str(pos["symbol"]).upper()] = int(pos["qty"])
        result = {"status": "OK", "detail": "", "at": now_ist().strftime("%H:%M:%S"), "reason": reason}

        if not self.kotak.logged_in:
            if local:
                result.update(status="UNKNOWN", detail="LIVE position on file but Kotak is not logged in")
            else:
                result.update(status="SKIPPED", detail="Kotak not logged in")
            return self._apply_reconcile(result)

        try:
            net = net_positions(self.kotak.positions())
        except Exception as exc:  # noqa: BLE001
            result.update(status="UNKNOWN", detail=f"Cannot read broker positions: {exc}")
            return self._apply_reconcile(result)

        prefixes = tuple(u.upper() for u in config.UNDERLYINGS)
        broker = {sym: q for sym, q in net.items() if q != 0 and sym.startswith(prefixes)}
        problems = []
        for sym, qty in local.items():
            if broker.get(sym, 0) != qty:
                problems.append(f"{sym}: bot {qty} vs broker {broker.get(sym, 0)}")
        for sym, qty in broker.items():
            if sym not in local:
                problems.append(f"{sym}: broker holds {qty} but the bot has no such position")
        if problems:
            result.update(status="MISMATCH", detail="; ".join(problems))
        else:
            result["detail"] = "Bot and broker positions agree"
            if pos and pos.get("mode") == "LIVE":
                pos["broker_verified"] = True
        return self._apply_reconcile(result)

    def _apply_reconcile(self, result: dict) -> dict:
        with self.lock:
            self.reconcile_status = result
            self._last_reconcile = time.monotonic()
            live_relevant = self.live or bool(self.position and self.position.get("mode") == "LIVE")
            status = result["status"]
            if status in ("MISMATCH", "UNKNOWN") and live_relevant:
                self.entries_paused = f"RECONCILE {status}: {result['detail']}"
                self.event(f"{self.entries_paused} - new entries paused", "error")
            elif status in ("OK", "SKIPPED") and self.entries_paused.startswith("RECONCILE"):
                self.entries_paused = ""
                self.event("Reconcile OK - entries resumed")
            self._persist()
        return result

    def _maybe_reconcile(self):
        if not self.kotak.logged_in:
            return
        live_relevant = self.live or bool(self.position and self.position.get("mode") == "LIVE")
        if not live_relevant:
            return
        every = max(15, int(self.settings.get("reconcile_every_sec", 60)))
        if time.monotonic() - self._last_reconcile >= every:
            self.reconcile("periodic")

    def _live_exit_qty(self, pos: dict):
        """Quantity that may safely be sold. Prevents selling a position that is already gone.

        Only trusts the broker's book once it has matched this position before
        (broker_verified), so a symbol-format difference can never block an exit.
        """
        qty = int(pos["qty"])
        if not pos.get("broker_verified"):
            return qty, ""
        try:
            net = net_positions(self.kotak.positions())
        except Exception as exc:  # noqa: BLE001
            return qty, f"broker position check unavailable ({exc}); using the bot's quantity"
        have = net.get(str(pos["symbol"]).upper(), 0)
        if have <= 0:
            return 0, "no long position at the broker"
        if have < qty:
            return have, f"broker holds only {have}"
        return qty, ""

    def _entry_block_reason(self) -> str:
        if self.manual_intervention:
            return f"manual intervention required: {self.manual_intervention}"
        if self.entries_paused:
            return f"entries paused: {self.entries_paused}"
        if self.pnl_unknown:
            return "today's live P&L is incomplete (a fill price was missing) - entries blocked until tomorrow or acknowledged"
        return ""

    def _fatal(self, message: str):
        """Stop trading and require a human to verify broker state."""
        self.running = False
        self.manual_intervention = message
        self.event(message, "error")
        self._persist()

    def ack_halt(self, clear_position: bool = False) -> dict:
        """Human confirms broker state was checked. Never sends an order."""
        with self.lock:
            if clear_position and self.position:
                sym = self.position.get("symbol")
                self.position = None
                self.event(f"Local record of {sym} CLEARED by operator (no order sent)", "warn")
            self.manual_intervention = ""
            self.entries_paused = ""
            self.pnl_unknown = False
            self.event("Halt acknowledged by operator", "warn")
            self._persist()
            return {"ok": True, "message": "Acknowledged. Start the bot when ready."}

    def after_login(self) -> dict:
        self.start_market_feed()
        return self.reconcile("login")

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
            self.pnl_unknown = False
            self.event("New trading day: counters reset")
            self._persist()
    # ---------------- controls ----------------
    def start(self) -> dict:
        with self.lock:
            if self.manual_intervention:
                return {"ok": False, "message": f"Cannot start: {self.manual_intervention}"}
            if self.running:
                return {"ok": True, "message": "Already running"}
            self.running = True
            if self.thread is None:  # a guardian thread may still be alive while a position is open
                self.thread = threading.Thread(target=self._loop, daemon=True)
                self.thread.start()
            self.event(f"Bot STARTED in {'LIVE' if self.live else 'PAPER'} mode")
            return {"ok": True, "message": "Bot started"}

    def stop(self):
        """Stop taking NEW entries. An open position keeps being managed (stops, 15:15 square-off)."""
        with self.lock:
            self.running = False
            if self.position:
                self.event("Bot STOPPED for new entries. The open position is STILL HELD and is still "
                           "protected by its stop and the square-off time. Use Square Off to close it now.", "warn")
            else:
                self.event("Bot STOPPED")

    def set_live(self, on: bool) -> dict:
        with self.lock:
            if on:
                if not config.ALLOW_LIVE:
                    return {"ok": False, "message": "Set ALLOW_LIVE=true in .env and restart to allow live orders"}
                if not self.kotak.logged_in:
                    return {"ok": False, "message": "Login to Kotak Neo first"}
                if self.position:
                    return {"ok": False, "message": "Close the open position before switching to LIVE"}
                if self.manual_intervention or self.entries_paused or self.pnl_unknown:
                    return {"ok": False, "message": f"Acknowledge the halt first: {self._entry_block_reason()}"}
                rec = self.reconcile("arming LIVE")
                if rec["status"] != "OK":
                    return {"ok": False, "message": f"Cannot arm LIVE: reconcile {rec['status']}: {rec['detail']}"}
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
            self._persist()

    # ---------------- main loop ----------------
    def _loop(self):
        # Monitor state every second. Historical candles are fetched only at the
        # configured poll interval; never hammer the historical REST endpoint.
        while True:
            with self.lock:
                # Keep running while a position is open, even after Stop: Stop is not Square Off.
                # A manual_intervention halt means "send no more orders", so the loop ends then too.
                keep = (self.running or bool(self.position)) and not self.manual_intervention
                if not keep:
                    self.thread = None
                    break
            try:
                interval = max(1, int(self.settings["poll_seconds"]))
                refresh = (not self.last_eval or
                           time.monotonic() - self._last_data_refresh >= interval)
                self.tick(refresh_data=refresh, allow_entries=self.running)
                if refresh:
                    self._last_data_refresh = time.monotonic()
                self._maybe_reconcile()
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
            self.spot_obs_ts = quote.get("ts") or time.time()
            return
        if not force and time.time() - self._spot_ts < 3:
            return
        self._spot_ts = time.time()
        if not self.kotak.cfg.get("consumer_key"):
            return
        try:
            self.spot = self.kotak.index_ltp(config.UNDERLYINGS[self.settings["underlying"]]["kotak"])
            self.spot_time = now_ist().strftime("%H:%M:%S")
            self.spot_obs_ts = time.time()
        except Exception as e:  # noqa: BLE001
            self.data_note = f"Live quote failed: {e}"

    def _spot_fresh(self, max_age: float = 15.0) -> bool:
        return self.spot is not None and self.spot_obs_ts > 0 and (time.time() - self.spot_obs_ts) <= max_age

    def _signal_age_seconds(self, ev: dict, now):
        """Seconds since the signal candle CLOSED (negative = candle still open / clock skew)."""
        try:
            start = pd.Timestamp(ev["time"])
            if start.tzinfo is None:
                start = start.tz_localize(IST)
            end = start.to_pydatetime() + dt.timedelta(minutes=int(MINUTES.get(self.settings["timeframe"], 5)))
            return (now - end).total_seconds()
        except Exception:  # noqa: BLE001
            return None

    def _fetch_premium_quote(self):
        """Option premium quote for the open position, fetched WITHOUT the engine lock."""
        pos = self.position
        if not pos or not pos.get("token") or not self.kotak.logged_in:
            return
        if time.time() - self._premium_quote_ts < 3:
            return
        self._premium_quote_ts = time.time()
        try:
            self._premium_cache = (pos["token"], self.kotak.ltp(pos["token"]))
        except Exception as exc:  # noqa: BLE001
            log.warning("Premium quote failed: %s", exc)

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

    def tick(self, refresh_data: bool = True, allow_entries: bool = True):
        # Network calls (candles, quotes) run WITHOUT the engine lock so Square Off and
        # the status endpoint are never stuck behind a slow broker request.
        with self.lock:
            self.reset_day_if_needed()
            self.last_tick = now_ist().strftime("%H:%M:%S")
        if self.kotak.logged_in:
            self.start_market_feed()
        ev = self.refresh_data() if refresh_data else self.last_eval
        if not ev:
            return
        self.update_spot()
        self._fetch_premium_quote()
        with self.lock:
            self._tick_locked(ev, refresh_data, allow_entries)

    def _tick_locked(self, ev: dict, refresh_data: bool, allow_entries: bool = True):
        t = now_ist()
        s = self.settings
        # Use the streaming underlying price for position display/P&L estimates.
        if self.spot is not None:
            ev = dict(ev)
            ev["price"] = self.spot
        new_candle = refresh_data and ev.get("time") != self.last_candle
        self.last_candle = ev.get("time")

        if self.position:
            if self.manual_intervention:
                return  # a human must verify broker state; send no more orders
            self._mark_to_market(ev)
            if t.time() >= hhmm(s["square_off_time"]):
                return self.exit_position("Time square-off")

            pos = self.position
            # Daily loss limit counts the OPEN position too, not just closed trades.
            realised = self.live_day_pnl if pos.get("mode") == "LIVE" else self.paper_day_pnl
            open_pnl = pos.get("pnl")
            if open_pnl is not None and realised + open_pnl <= -abs(float(s["max_daily_loss"])):
                self.halted_reason = "Max daily loss reached (incl. open P&L)"
                return self.exit_position(
                    f"Daily loss limit: realised {realised:+.0f} + open {open_pnl:+.0f}")

            # Intrabar stop on the live underlying price. Needs several DISTINCT fresh
            # observations beyond the stop so a single bad tick cannot trigger an exit.
            if s.get("intrabar_stop", True) and self._spot_fresh():
                price = self.spot
                beyond = price <= pos["stop"] if pos["side"] == "CE" else price >= pos["stop"]
                if beyond:
                    if pos.get("breach_ts") != self.spot_obs_ts:
                        pos["breach_n"] = int(pos.get("breach_n") or 0) + 1
                        pos["breach_ts"] = self.spot_obs_ts
                    if pos["breach_n"] >= max(1, int(s.get("stop_confirm_ticks", 2))):
                        return self.exit_position(
                            f"Intrabar stop {pos['stop']:.2f} (price {price:.2f})", spot_hint=price)
                else:
                    pos["breach_n"], pos["breach_ts"] = 0, None

            if new_candle and ev.get("atr"):
                if stop_hit(pos, ev["high"], ev["low"]):
                    px = None
                    if ev.get("open") is not None:
                        px = get_gap_aware_exit_price(pos, ev["open"], ev["high"], ev["low"])
                    return self.exit_position(f"Stop hit @ {pos['stop']:.2f}", spot_hint=px)
                if s["exit_on_di_reverse"] and (
                    (pos["side"] == "CE" and not ev["bull_trend"]) or (pos["side"] == "PE" and ev["bull_trend"])):
                    return self.exit_position("Opposite DI crossover")
                update_trailing_stop(pos, ev["high"], ev["low"], ev["atr"], s)
                self._persist()  # trailing stop moved
            return

        if not allow_entries or not new_candle:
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

        block = self._entry_block_reason()
        if block:
            return self.event(f"{ev['signal']} signal ignored: {block}", "warn")

        active_day_pnl = self.live_day_pnl if self.live else self.paper_day_pnl
        self.day_pnl = active_day_pnl

        if self.halted_reason.startswith("Max daily loss") or active_day_pnl <= -abs(float(s["max_daily_loss"])):
            self.halted_reason = self.halted_reason or "Max daily loss reached"
            return self.event(f"{ev['signal']} signal ignored: {self.halted_reason}", "warn")

        age = self._signal_age_seconds(ev, t)
        if age is not None and age > float(s.get("max_signal_age_sec", 90)):
            return self.event(
                f"{ev['signal']} signal ignored: stale ({age:.0f}s after its candle closed; "
                f"limit {s.get('max_signal_age_sec', 90)}s)", "warn")
        if self.live and not self._spot_fresh(30):
            return self.event(f"{ev['signal']} LIVE entry blocked: underlying price feed is stale", "warn")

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
        symbol, token, premium = f"{s['underlying']} {strike} {side}", None, None

        if self.kotak.logged_in:
            try:
                opt = self.kotak.find_option(
                    s["underlying"], strike, side, s["expiry"],
                    min_days=int(s.get("min_days_to_expiry", 1)),
                )
                symbol, token = opt["trading_symbol"], opt["token"]
                if opt["lot_size"] > 0:
                    lot_size = opt["lot_size"]
                if token:
                    try:
                        premium = self.kotak.ltp(token)
                    except Exception:  # noqa: BLE001
                        premium = None
            except ExpiryRuleError as e:
                # An expiry the rules forbid (0DTE) or cannot be determined: skip in paper AND live.
                return self.event(f"Entry skipped ({side}): {e}", "warn")
            except Exception as e:
                if self.live:
                    return self.event(
                        f"LIVE entry aborted, option lookup failed: {e}",
                        "error",
                    )
                self.event(
                    f"Option lookup failed (paper continues): {e}", "warn"
                )

        init_stop = ev["low"] if side == "CE" else ev["high"]
        lots, size_note = compute_lots(
            lots=int(s["lots"]), lot_size=lot_size,
            risk_per_trade_rs=float(s.get("risk_per_trade_rs", 0.0)), max_lots=int(s.get("max_lots", 5)),
            spot=ev["price"], stop=init_stop, delta=float(s["paper_delta"]), premium=premium,
            max_premium_outlay_rs=float(s.get("max_premium_outlay_rs", 0.0)), require_premium=self.live,
        )
        if lots < 1:
            return self.event(f"Entry skipped ({side}): {size_note}", "warn")
        if size_note:
            self.event(f"Sizing: {size_note}")
        requested_qty = lots * lot_size

        if self.live:
            rec = self.reconcile("pre-entry")
            if rec["status"] != "OK":
                return self.event(
                    f"LIVE entry blocked: reconcile {rec['status']}: {rec['detail']}", "error"
                )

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
            return self._fatal(
                f"ENTRY STATUS UNRESOLVED: order {r.get('order_no')} "
                f"status={r.get('status')}. BOT STOPPED. "
                f"Verify the order and actual filled quantity in Kotak "
                f"before restarting."
            )

        try:
            filled_qty = int(r.get("filled_quantity"))
        except (TypeError, ValueError):
            filled_qty = 0

        if filled_qty <= 0 or filled_qty > requested_qty:
            return self._fatal(
                f"INVALID ENTRY FILL QUANTITY for order "
                f"{r.get('order_no')}. BOT STOPPED. Verify broker order."
            )

        if state == "filled" and filled_qty != requested_qty:
            return self._fatal(
                f"ENTRY FILL MISMATCH for order {r.get('order_no')}. "
                f"BOT STOPPED. Verify broker order."
            )

        if state == "partial" and filled_qty >= requested_qty:
            return self._fatal(
                f"INVALID PARTIAL FILL for order {r.get('order_no')}. "
                f"BOT STOPPED. Verify broker order."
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
        self._persist()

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
        elif pos.get("token") and self.kotak.logged_in:
            token, quote = self._premium_cache
            if token == pos["token"] and quote is not None:
                pos["ltp_premium"] = quote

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

    def _record_trade(self, pos: dict, qty: int, exit_prem, pnl, spot, reason: str, live_pos: bool) -> dict:
        """Book a closed trade into history, daily P&L and the CSV log."""
        trade = {
            "mode": pos["mode"], "side": pos["side"], "symbol": pos["symbol"], "qty": qty,
            "entry_time": pos["entry_time"], "entry_underlying": pos["entry_underlying"],
            "entry_premium": pos["entry_premium"],
            "exit_time": now_ist().strftime("%Y-%m-%d %H:%M:%S"), "exit_underlying": spot,
            "exit_premium": exit_prem, "pnl": pnl, "reason": reason,
        }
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
        self._persist()
        return trade

    def exit_position(self, reason: str, spot_hint=None) -> dict:
        with self.lock:
            pos = self.position
            if not pos:
                return {"ok": False, "message": "No open position"}
            live_pos = pos["mode"] == "LIVE"
            b = self.kotak if live_pos else self.paper
            spot = spot_hint if spot_hint is not None else self.last_eval.get("price", pos["ltp_underlying"])

            if live_pos:
                sellable, note = self._live_exit_qty(pos)
                if sellable <= 0:
                    # The broker no longer holds this position. Selling would open a SHORT.
                    self.entries_paused = f"RECONCILE MISMATCH: {pos['symbol']} not found at broker ({note})"
                    self.event(
                        f"EXIT SKIPPED for {pos['symbol']}: {note}. No order sent; "
                        f"position record closed. Check the Kotak app.", "error")
                    self._record_trade(pos, int(pos["qty"]), None, None, spot,
                                       f"{reason} (position not found at broker - closed externally?)", live_pos)
                    return {"ok": True, "message": "Position was already closed at the broker; no order sent"}
                if sellable < int(pos["qty"]):
                    self.event(f"EXIT quantity reduced {pos['qty']} -> {sellable}: {note}", "warn")
                    pos["qty"] = sellable

            orig_qty = int(pos["qty"])
            fills = []                      # [(qty, premium_or_None)] for every executed slice
            r, filled = {"avg_price": None, "ltp": None}, False

            def fill_price(res):
                px = res.get("avg_price")
                if not live_pos and px is None:
                    px = res.get("ltp")
                if not live_pos and px is None:
                    px = pos.get("ltp_premium")
                return px

            for attempt in range(3):
                if int(pos["qty"]) <= 0:
                    filled = True
                    break
                try:  # limit at LTP-buffer; each retry widens the buffer (x2, x4)
                    r = self._execute(b, pos["symbol"], pos.get("token"), pos["qty"], "S", widen=2 ** attempt)
                except Exception as e:  # noqa: BLE001  (order never accepted -> safe to retry)
                    self.event(f"EXIT ORDER FAILED (attempt {attempt + 1}): {e}", "error")
                    time.sleep(1)
                    continue
                if r["state"] == "filled":
                    fills.append((int(pos["qty"]), fill_price(r)))
                    pos["qty"] = 0
                    filled = True
                    break
                if r["state"] == "partial":
                    # Order is terminal with part filled. Book the filled slice, shrink the position
                    # and retry ONLY the remainder; otherwise a later sell would oversell and go short.
                    done_qty = int(r["filled_quantity"])
                    fills.append((done_qty, fill_price(r)))
                    pos["qty"] = int(pos["qty"]) - done_qty
                    self.event(f"EXIT PARTIAL: sold {done_qty}, {pos['qty']} remaining - retrying remainder", "warn")
                    self._persist()
                    continue
                if r["state"] == "dead":
                    self.event(f"Exit attempt {attempt + 1} {r['status']}: {r['reason']} - retrying", "error")
                    continue
                break  # unknown/pending: never send a 2nd sell (avoids accidental short)
            if not filled:
                remaining = int(pos["qty"])
                if live_pos:
                    message = (f"LIVE exit not confirmed ({remaining} of {orig_qty} still held) - bot stopped. "
                               "Verify and square off manually in Kotak Neo.")
                else:
                    message = "PAPER exit was not confirmed - bot stopped for safety."
                if len(fills) and live_pos:
                    # Realised P&L of the slices that DID fill still counts toward today's loss.
                    self._book_partial(pos, fills, spot)
                self._fatal(message)
                return {"ok": False, "message": message}

            # Live realised P&L must use the broker's actual exit average price(s).
            if fills and all(px is not None for _, px in fills):
                total = sum(q for q, _ in fills)
                exit_prem = sum(q * px for q, px in fills) / total
            else:
                exit_prem = None

            pnl_pos = {**pos, "qty": orig_qty}
            pnl_value = self._pnl(pnl_pos, exit_prem, spot)
            pnl = round(pnl_value, 2) if pnl_value is not None else None
            if live_pos and pnl is None:
                # Fail closed: an unknown loss must not silently reset the daily loss cap.
                self.pnl_unknown = True
                self.halted_reason = "Live P&L incomplete (broker fill price missing)"

            trade = self._record_trade(pos, orig_qty, exit_prem, pnl, spot, reason, live_pos)
            pnl_text = f"{pnl:+.2f}" if pnl is not None else "unavailable (broker fill price missing) - entries blocked"
            self.event(f"EXIT {trade['mode']}: SELL {trade['symbol']} | {reason} | P&L {pnl_text}",
                       "warn" if live_pos else "info")
            return {"ok": True, "message": f"Exited: {reason}"}

    def _book_partial(self, pos: dict, fills: list, spot):
        """Count realised P&L of exit slices when the exit did not finish."""
        entry = pos.get("entry_premium")
        if entry is None or any(px is None for _, px in fills):
            self.pnl_unknown = True
            self.halted_reason = "Live P&L incomplete (partial exit without fill price)"
            return
        realised = sum((px - entry) * q for q, px in fills)
        self.live_day_pnl += realised
        self.day_pnl = self.live_day_pnl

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
        """Snapshot for the dashboard. If an order is in flight (lock held) serve the last snapshot."""
        if not self.lock.acquire(timeout=1.0):
            if self._status_cache is not None:
                return {**self._status_cache, "busy": True}
            self.lock.acquire()
        try:
            snap = self._build_status()
            self._status_cache = snap
            return snap
        finally:
            self.lock.release()

    def _build_status(self) -> dict:
        if True:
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
                "entries_paused": self.entries_paused, "manual_intervention": self.manual_intervention,
                "pnl_unknown": self.pnl_unknown, "reconcile": self.reconcile_status,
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
