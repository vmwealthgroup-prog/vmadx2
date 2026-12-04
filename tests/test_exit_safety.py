"""Mocked-broker scenarios for exits: partial fills, unknown status, lock behaviour, STOP semantics."""
import datetime as dt
import threading
import time

import pytest

import engine.trader as trader_module
from engine.trader import IST, Trader
from tests.test_state_reconcile import FakeKotak, live_position, sig


def make_live_bot(qty=65):
    bot = Trader()
    bot.kotak = FakeKotak([])
    bot.position = live_position(qty=qty)
    return bot


def scripted(results, calls):
    it = iter(results)

    def fake(b, sym, tok, qty, side, widen=1.0):
        calls.append((qty, side))
        return next(it)

    return fake


# ---------------- partial exit fills ----------------
def test_partial_then_full_fill_books_one_trade_with_weighted_price():
    bot = make_live_bot(65)
    calls = []
    bot._execute = scripted([
        {"state": "partial", "filled_quantity": 30, "avg_price": 120.0, "status": "cancelled", "reason": ""},
        {"state": "filled", "avg_price": 110.0, "ltp": 110.0},
    ], calls)
    res = bot.exit_position("stop")
    assert res["ok"] is True
    assert calls == [(65, "S"), (35, "S")]                    # remainder only, never the full qty again
    trade = bot.live_trades[0]
    assert trade["qty"] == 65
    assert trade["exit_premium"] == pytest.approx((30 * 120 + 35 * 110) / 65)
    assert trade["pnl"] == pytest.approx(30 * 20 + 35 * 10)   # entry premium is 100
    assert bot.live_day_pnl == pytest.approx(950.0)
    assert bot.position is None


def test_partial_then_unresolved_keeps_only_remaining_quantity():
    bot = make_live_bot(65)
    calls = []
    bot._execute = scripted([
        {"state": "partial", "filled_quantity": 30, "avg_price": 120.0, "status": "cancelled", "reason": ""},
        {"state": "unknown", "status": "pending", "reason": ""},
    ], calls)
    res = bot.exit_position("stop")
    assert res["ok"] is False
    assert bot.position["qty"] == 35                          # NOT 65
    assert bot.manual_intervention and bot.running is False
    assert bot.live_day_pnl == pytest.approx(600.0)           # realised slice still counted
    # State on disk matches, so a restart cannot re-sell 65.
    again = Trader()
    assert again.position["qty"] == 35


def test_second_square_off_after_partial_sells_only_remainder():
    bot = make_live_bot(65)
    bot._execute = scripted([
        {"state": "partial", "filled_quantity": 30, "avg_price": 120.0, "status": "cancelled", "reason": ""},
        {"state": "unknown", "status": "pending", "reason": ""},
    ], [])
    bot.exit_position("stop")
    bot.ack_halt()
    calls = []
    bot._execute = scripted([{"state": "filled", "avg_price": 105.0, "ltp": 105.0}], calls)
    bot.exit_position("manual")
    assert calls == [(35, "S")]


def test_unknown_exit_status_never_sends_a_second_sell():
    bot = make_live_bot(65)
    calls = []
    bot._execute = scripted([{"state": "unknown", "status": "pending", "reason": ""}], calls)
    res = bot.exit_position("stop")
    assert res["ok"] is False and len(calls) == 1
    assert bot.position["qty"] == 65 and bot.manual_intervention


def test_rejected_exit_is_retried_with_wider_buffer():
    bot = make_live_bot(65)
    widen = []

    def fake(b, sym, tok, qty, side, widen_=None, **kw):
        widen.append(kw.get("widen", widen_))
        return {"state": "dead", "status": "rejected", "reason": "price band"} if len(widen) < 3 else \
            {"state": "filled", "avg_price": 90.0, "ltp": 90.0}

    bot._execute = lambda b, sym, tok, qty, side, widen=1.0: fake(b, sym, tok, qty, side, widen=widen)
    assert bot.exit_position("stop")["ok"] is True
    assert widen == [1, 2, 4]


# ---------------- fail-closed P&L ----------------
def test_missing_live_fill_price_blocks_new_entries():
    bot = make_live_bot(65)
    bot._execute = scripted([{"state": "filled", "avg_price": None, "ltp": 111.0}], [])
    bot.exit_position("stop")
    assert bot.pnl_unknown is True and bot.live_trades[0]["pnl"] is None
    assert "incomplete" in bot._entry_block_reason()
    assert Trader().pnl_unknown is True                       # survives restart
    bot.ack_halt()
    assert bot._entry_block_reason() == ""


def test_pnl_unknown_clears_on_new_day():
    bot = Trader()
    bot.pnl_unknown = True
    bot.day = bot.day - dt.timedelta(days=1)
    bot.reset_day_if_needed()
    assert bot.pnl_unknown is False


# ---------------- kill switch is not stuck behind network fetches ----------------
def test_square_off_not_blocked_by_slow_candle_fetch():
    bot = Trader()
    bot.enter_position(sig())
    assert bot.position is not None
    started, release = threading.Event(), threading.Event()

    def slow_refresh():
        started.set()
        release.wait(10)
        return {"time": "t", "atr": 25.0, "high": 25010.0, "low": 24990.0, "price": 25000.0, "bull_trend": True,
                "signal": None, "reason": "x"}

    bot.refresh_data = slow_refresh
    bot.update_spot = lambda **k: None
    worker = threading.Thread(target=bot.tick, kwargs={"refresh_data": True}, daemon=True)
    worker.start()
    assert started.wait(2)
    t0 = time.monotonic()
    res = bot.exit_position("Manual square-off")
    elapsed = time.monotonic() - t0
    release.set()
    worker.join(3)
    assert res["ok"] is True
    assert elapsed < 1.0, f"square-off waited {elapsed:.1f}s behind a candle fetch"


def test_status_returns_cached_snapshot_while_order_in_flight():
    bot = Trader()
    first = bot.status()
    assert "busy" not in first
    held = threading.Event()
    done = threading.Event()

    def hold():
        with bot.lock:
            held.set()
            done.wait(3)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    held.wait(1)
    t0 = time.monotonic()
    snap = bot.status()
    elapsed = time.monotonic() - t0
    done.set()
    t.join()
    assert snap["busy"] is True and elapsed < 2.0


# ---------------- STOP is not SQUARE OFF ----------------
def force_time(monkeypatch, hh, mm):
    fixed = dt.datetime(2026, 12, 4, hh, mm, tzinfo=IST)     # a Friday
    monkeypatch.setattr(trader_module, "now_ist", lambda: fixed)


def ev_stub():
    return {"time": "2026-12-04 15:10:00+05:30", "atr": 25.0, "high": 25010.0, "low": 24990.0,
            "price": 25000.0, "bull_trend": True, "signal": None, "reason": "none"}


def test_stop_keeps_guarding_open_position_and_squares_off_at_1515(monkeypatch):
    force_time(monkeypatch, 10, 0)
    bot = Trader()
    bot.settings["poll_seconds"] = 1
    bot.refresh_data = ev_stub
    bot.update_spot = lambda **k: None
    bot.enter_position(sig())
    bot.start()
    bot.stop()                                               # operator hits Stop with a position open
    time.sleep(1.3)
    assert bot.thread is not None and bot.thread.is_alive()  # guardian still running
    assert bot.position is not None

    force_time(monkeypatch, 15, 16)                          # past the square-off time
    deadline = time.time() + 6
    while bot.position is not None and time.time() < deadline:
        time.sleep(0.2)
    assert bot.position is None
    assert bot.paper_trades[0]["reason"] == "Time square-off"
    deadline = time.time() + 4
    while bot.thread is not None and time.time() < deadline:
        time.sleep(0.2)
    assert bot.thread is None                                # nothing left to guard


def test_stopped_bot_takes_no_new_entries():
    bot = Trader()
    ev = {**sig(), "time": "x"}
    bot.refresh_data = lambda: ev
    bot.update_spot = lambda **k: None
    bot.tick(refresh_data=True, allow_entries=False)
    assert bot.position is None


def test_manual_intervention_stops_all_orders_from_the_guardian():
    bot = Trader()
    bot.enter_position(sig())
    bot._fatal("verify at broker")
    sent = []
    bot._execute = lambda *a, **k: sent.append(1)
    bot.refresh_data = ev_stub
    bot.update_spot = lambda **k: None
    bot.tick(refresh_data=True)
    assert sent == [] and bot.position is not None
