import datetime as dt
import time

import engine.trader as trader_module
from engine.trader import IST, Trader
from tests.test_state_reconcile import sig


def at(monkeypatch, hh, mm):
    fixed = dt.datetime(2026, 12, 4, hh, mm, tzinfo=IST)
    monkeypatch.setattr(trader_module, "now_ist", lambda: fixed)
    return fixed


def ev(price=25000.0, time_str="2026-12-04 10:00:00+05:30", **kw):
    base = {"time": time_str, "price": price, "high": price + 10, "low": price - 10, "open": price,
            "atr": 25.0, "bull_trend": True, "signal": None, "reason": "none"}
    base.update(kw)
    return base


def open_ce(bot, stop=24980.0):
    bot.enter_position(sig())
    bot.position["stop"] = stop
    return bot.position


def feed(bot, price, ts=None):
    bot.spot = price
    bot.spot_obs_ts = ts if ts is not None else time.time()


def tick(bot, e):
    bot.last_eval = e
    bot.refresh_data = lambda: e
    bot.update_spot = lambda **k: None
    bot.tick(refresh_data=False)


# ---------------- intrabar stop ----------------
def test_intrabar_stop_needs_two_distinct_fresh_observations(monkeypatch):
    at(monkeypatch, 10, 5)
    bot = Trader()
    pos = open_ce(bot)
    bot.last_eval = ev()
    feed(bot, 24975.0, ts=time.time())
    tick(bot, ev(24975.0))
    assert bot.position is not None and pos["breach_n"] == 1     # one tick is not enough
    tick(bot, ev(24975.0))                                       # same observation again: not counted
    assert bot.position is not None and pos["breach_n"] == 1
    feed(bot, 24974.0, ts=time.time() + 0.1)                     # a second distinct observation
    tick(bot, ev(24974.0))
    assert bot.position is None
    assert bot.paper_trades[0]["reason"].startswith("Intrabar stop")
    assert bot.paper_trades[0]["exit_underlying"] == 24974.0


def test_intrabar_bad_tick_recovers_and_resets_counter(monkeypatch):
    at(monkeypatch, 10, 5)
    bot = Trader()
    pos = open_ce(bot)
    bot.last_eval = ev()
    feed(bot, 24970.0, ts=time.time())                           # spike through the stop
    tick(bot, ev(24970.0))
    assert pos["breach_n"] == 1
    feed(bot, 25005.0, ts=time.time() + 0.1)                     # next tick is back above
    tick(bot, ev(25005.0))
    assert bot.position is not None and pos["breach_n"] == 0


def test_stale_spot_never_triggers_intrabar_stop(monkeypatch):
    at(monkeypatch, 10, 5)
    bot = Trader()
    pos = open_ce(bot)
    bot.last_eval = ev()
    feed(bot, 24970.0, ts=time.time() - 60)                      # a minute old
    for _ in range(3):
        tick(bot, ev(24970.0))
    assert bot.position is not None and not pos.get("breach_n")


def test_intrabar_pe_side(monkeypatch):
    at(monkeypatch, 10, 5)
    bot = Trader()
    bot.enter_position({**sig(), "signal": "PE", "bull_trend": False})
    bot.position["stop"] = 25020.0
    bot.last_eval = ev()
    feed(bot, 25030.0, ts=time.time())
    tick(bot, ev(25030.0))
    feed(bot, 25031.0, ts=time.time() + 0.1)
    tick(bot, ev(25031.0))
    assert bot.position is None


def test_intrabar_can_be_disabled(monkeypatch):
    at(monkeypatch, 10, 5)
    bot = Trader()
    bot.settings["intrabar_stop"] = False
    open_ce(bot)
    bot.last_eval = ev()
    for i in range(3):
        feed(bot, 24970.0, ts=time.time() + i)
        tick(bot, ev(24970.0))
    assert bot.position is not None


def test_closed_candle_stop_uses_gap_aware_price(monkeypatch):
    at(monkeypatch, 10, 5)
    bot = Trader()
    open_ce(bot, stop=24980.0)
    e = ev(24940.0, time_str="2026-12-04 10:00:00+05:30", open=24950.0, high=24960.0, low=24930.0)
    bot.last_candle = "older"
    bot.refresh_data = lambda: e
    bot.update_spot = lambda **k: None
    bot.tick(refresh_data=True)
    assert bot.position is None
    assert bot.paper_trades[0]["exit_underlying"] == 24950.0     # gapped below the stop: open, not 24980


# ---------------- daily loss includes the open position ----------------
def test_daily_loss_limit_counts_open_pnl(monkeypatch):
    at(monkeypatch, 10, 5)
    bot = Trader()
    open_ce(bot)
    bot.paper_day_pnl = -2800.0
    bot.settings["intrabar_stop"] = False
    bot.last_eval = ev()
    # underlying down 20 pts: paper estimate = -20 * 0.5 * 65 = -650 -> total -3450 beyond the 3000 cap
    tick(bot, ev(24980.5, low=24981.0))
    assert bot.position is None
    assert bot.paper_trades[0]["reason"].startswith("Daily loss limit")
    assert bot.halted_reason.startswith("Max daily loss")


def test_after_loss_kill_new_entries_stay_blocked(monkeypatch):
    at(monkeypatch, 10, 5)
    bot = Trader()
    bot.halted_reason = "Max daily loss reached (incl. open P&L)"
    bot.paper_day_pnl = -2000.0                                  # realised alone is under the cap
    e = {**sig(), "time": "2026-12-04 10:00:00+05:30", "open": 25000.0}
    bot.refresh_data = lambda: e
    bot.update_spot = lambda **k: None
    bot.tick(refresh_data=True)
    assert bot.position is None


# ---------------- stale signals ----------------
def test_stale_signal_after_restart_is_ignored(monkeypatch):
    at(monkeypatch, 10, 30)                                      # candle closed 10:05 -> 25 min old
    bot = Trader()
    e = {**sig(), "time": "2026-12-04 10:00:00+05:30"}
    bot.refresh_data = lambda: e
    bot.update_spot = lambda **k: None
    bot.tick(refresh_data=True)
    assert bot.position is None
    assert any("stale" in x["msg"] for x in bot.events)


def test_fresh_signal_is_accepted(monkeypatch):
    at(monkeypatch, 10, 5)                                       # candle just closed at 10:05
    bot = Trader()
    bot.refresh_data = lambda: {**sig(), "time": "2026-12-04 10:00:00+05:30"}
    bot.update_spot = lambda **k: None
    bot.tick(refresh_data=True)
    assert bot.position is not None


def test_live_entry_blocked_when_price_feed_stale(monkeypatch):
    at(monkeypatch, 10, 5)
    bot = Trader()
    bot.live = True
    bot.spot, bot.spot_obs_ts = 25000.0, time.time() - 120
    bot.refresh_data = lambda: {**sig(), "time": "2026-12-04 10:00:00+05:30"}
    bot.update_spot = lambda **k: None
    bot.tick(refresh_data=True)
    assert bot.position is None
    assert any("feed is stale" in x["msg"] for x in bot.events)
