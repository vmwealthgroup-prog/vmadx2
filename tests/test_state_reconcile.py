import json
import os

import pytest

import engine.state as state
from broker.kotak_neo import KotakNeo, PositionParseError, net_positions
from engine.trader import Trader


def sig():
    return {"signal": "CE", "reason": "t", "time": "2026-12-04 10:00:00+05:30", "price": 25000.0,
            "high": 25020.0, "low": 24980.0, "atr": 25.0, "bull_trend": True}


class FakeKotak:
    """Minimal stand-in for KotakNeo: only what reconcile() / exits touch."""

    def __init__(self, rows=None, error=None, logged_in=True):
        self.rows, self.error, self.logged_in = rows or [], error, logged_in
        self.cfg = {}
        self._feed_name = None
        self.last_error = ""
        self.feed_status = "OFF"
        self.feed_error = ""

    def positions(self):
        if self.error:
            raise RuntimeError(self.error)
        return self.rows

    def find_option(self, underlying, strike, opt_type, expiry="", **_):
        return {"trading_symbol": "NIFTY25DEC25000CE", "token": "1", "lot_size": 65, "expiry": "25DEC2099"}

    def ltp(self, token, segment="nse_fo"):
        return 100.0

    def profile_snapshot(self):
        return {}

    def index_quote(self):
        return None

    def start_index_feed(self, name):
        pass


def row(sym, buy=0, sell=0, prod="MIS"):
    return {"trdSym": sym, "flBuyQty": str(buy), "flSellQty": str(sell), "cfBuyQty": "0", "cfSellQty": "0", "prod": prod}


def live_position(symbol="NIFTY25DEC25000CE", qty=65, verified=False):
    return {"side": "CE", "symbol": symbol, "token": "123", "qty": qty, "strike": 25000,
            "entry_time": "2026-12-04 10:00:00", "entry_underlying": 25000.0, "entry_premium": 100.0,
            "stop": 24980.0, "initial_stop": 24980.0, "best_price": 25000.0, "tsl_active": False,
            "order_no": "1", "mode": "LIVE", "ltp_underlying": 25000.0, "ltp_premium": 100.0,
            "pnl": 0.0, "broker_verified": verified}


# ---------------- persistence ----------------
def test_counters_and_position_survive_restart():
    bot = Trader()
    bot.day_trades = 2
    bot.paper_day_pnl = -1500.0
    bot.live_day_pnl = -800.0
    bot.enter_position(sig())
    assert bot.position is not None

    again = Trader()
    assert again.day_trades == bot.day_trades
    assert again.paper_day_pnl == -1500.0
    assert again.live_day_pnl == -800.0
    assert again.position is not None and again.position["restored"] is True
    # Restart is always disarmed and stopped.
    assert again.live is False and again.running is False


def test_restart_does_not_reset_daily_loss_cap():
    bot = Trader()
    bot.paper_day_pnl = -3500.0   # beyond the 3000 cap
    bot._persist()
    again = Trader()
    assert again.paper_day_pnl == -3500.0


def test_previous_day_counters_not_restored_but_position_is():
    bot = Trader()
    bot.enter_position(sig())
    data = json.load(open(state.STATE_FILE))
    data["day"] = "2026-01-01"
    data["day_trades"] = 3
    json.dump(data, open(state.STATE_FILE, "w"))
    again = Trader()
    assert again.day_trades == 0
    assert again.position is not None
    assert "previous day" in again.entries_paused


def test_corrupt_state_fails_closed_and_is_quarantined():
    with open(state.STATE_FILE, "w") as f:
        f.write("{not json")
    bot = Trader()
    assert "unreadable" in bot.manual_intervention
    assert bot.start()["ok"] is False
    assert not os.path.exists(state.STATE_FILE)
    assert any(".corrupt-" in n for n in os.listdir(os.path.dirname(state.STATE_FILE)))


def test_atomic_save_leaves_no_temp_files():
    state.save({"day": "2026-12-04"})
    leftovers = [n for n in os.listdir(os.path.dirname(state.STATE_FILE)) if n.endswith(".tmp")]
    assert leftovers == []


def test_settings_restore_is_type_checked():
    bot = Trader()
    bot.settings["lots"] = 2
    bot._persist()
    data = json.load(open(state.STATE_FILE))
    data["settings"]["max_daily_loss"] = "lots of money"     # wrong type -> ignored
    data["settings"]["underlying"] = "DOGECOIN"              # unknown -> ignored
    json.dump(data, open(state.STATE_FILE, "w"))
    again = Trader()
    assert again.settings["lots"] == 2
    assert again.settings["max_daily_loss"] == 3000.0
    assert again.settings["underlying"] == "NIFTY"


# ---------------- broker position parsing ----------------
def test_net_positions_sums_buy_minus_sell_and_filters_product():
    rows = [row("NIFTY25DEC25000CE", buy=65, sell=0), row("NIFTY25DEC24000PE", buy=65, sell=65),
            row("NIFTY25DEC23000PE", buy=65, sell=0, prod="NRML")]
    assert net_positions(rows) == {"NIFTY25DEC25000CE": 65, "NIFTY25DEC24000PE": 0}


def test_net_positions_fails_closed_on_unknown_shape():
    with pytest.raises(PositionParseError):
        net_positions([{"trdSym": "NIFTY25DEC25000CE"}])           # no quantity fields
    with pytest.raises(PositionParseError):
        net_positions([{"flBuyQty": "1", "flSellQty": "0"}])       # no symbol


def test_kotak_positions_and_orders_exist_and_handle_empty_book():
    class Client:
        def positions(self):
            return {"stat": "Not_Ok", "emsg": "No Data"}

        def order_report(self):
            return {"stat": "Ok", "data": [{"nOrdNo": "1"}]}

    k = KotakNeo({})
    k.logged_in, k.client = True, Client()
    assert k.positions() == []
    assert k.orders() == [{"nOrdNo": "1"}]


def test_kotak_positions_real_error_is_not_swallowed():
    class Client:
        def positions(self):
            return {"stat": "Not_Ok", "emsg": "Session expired"}

    k = KotakNeo({})
    k.logged_in, k.client = True, Client()
    with pytest.raises(RuntimeError, match="Session expired"):
        k.positions()


# ---------------- reconcile ----------------
def test_reconcile_ok_marks_position_verified():
    bot = Trader()
    bot.kotak = FakeKotak([row("NIFTY25DEC25000CE", buy=65)])
    bot.position = live_position()
    r = bot.reconcile("test")
    assert r["status"] == "OK"
    assert bot.position["broker_verified"] is True
    assert bot.entries_paused == ""


def test_reconcile_mismatch_pauses_entries_and_never_orders():
    bot = Trader()
    bot.kotak = FakeKotak([row("NIFTY25DEC25000CE", buy=30)])
    bot.position = live_position(qty=65)
    r = bot.reconcile("test")
    assert r["status"] == "MISMATCH"
    assert bot.entries_paused.startswith("RECONCILE MISMATCH")
    assert "bot 65 vs broker 30" in r["detail"]


def test_reconcile_flags_unmanaged_broker_position_when_live_armed():
    bot = Trader()
    bot.live = True
    bot.kotak = FakeKotak([row("BANKNIFTY25DEC55000PE", buy=30)])
    r = bot.reconcile("test")
    assert r["status"] == "MISMATCH" and "no such position" in r["detail"]
    assert bot._entry_block_reason()


def test_reconcile_unreadable_is_unknown_and_pauses_live():
    bot = Trader()
    bot.live = True
    bot.kotak = FakeKotak(error="gateway timeout")
    assert bot.reconcile("test")["status"] == "UNKNOWN"
    assert bot.entries_paused.startswith("RECONCILE UNKNOWN")


def test_reconcile_clears_its_own_pause_when_healthy():
    bot = Trader()
    bot.live = True
    bot.kotak = FakeKotak(error="timeout")
    bot.reconcile("a")
    assert bot.entries_paused
    bot.kotak = FakeKotak([])
    assert bot.reconcile("b")["status"] == "OK"
    assert bot.entries_paused == ""


def test_paper_mode_not_paused_by_unrelated_broker_state():
    bot = Trader()
    bot.kotak = FakeKotak([row("NIFTY25DEC25000CE", buy=65)])   # manual position, bot in paper
    assert bot.reconcile("t")["status"] == "MISMATCH"
    assert bot.entries_paused == ""


def test_arming_live_requires_clean_reconcile(monkeypatch):
    import config
    monkeypatch.setattr(config, "ALLOW_LIVE", True)
    bot = Trader()
    bot.kotak = FakeKotak([row("NIFTY25DEC25000CE", buy=65)])
    res = bot.set_live(True)
    assert res["ok"] is False and "reconcile" in res["message"].lower()
    bot.kotak = FakeKotak([])
    assert bot.set_live(True)["ok"] is True


def test_live_entry_blocked_when_reconcile_not_ok():
    bot = Trader()
    bot.live = True
    bot.kotak = FakeKotak(error="down")
    placed = []
    bot.kotak.place = lambda *a, **k: placed.append(a)
    bot.enter_position(sig())
    assert bot.position is None and placed == []
    assert any("reconcile UNKNOWN" in e["msg"] for e in bot.events)


# ---------------- never sell what the broker no longer holds ----------------
def test_exit_does_not_sell_when_broker_position_is_gone():
    bot = Trader()
    bot.kotak = FakeKotak([])                       # broker shows nothing
    bot.position = live_position(verified=True)     # but it had matched before
    sold = []
    bot._execute = lambda *a, **k: sold.append(a) or {"state": "filled"}
    res = bot.exit_position("stop")
    assert res["ok"] is True and sold == []
    assert bot.position is None
    assert bot.live_trades[0]["pnl"] is None
    assert "closed externally" in bot.live_trades[0]["reason"]
    assert bot.entries_paused.startswith("RECONCILE")


def test_exit_quantity_capped_to_broker_holding():
    bot = Trader()
    bot.kotak = FakeKotak([row("NIFTY25DEC25000CE", buy=30)])
    bot.position = live_position(qty=65, verified=True)
    qtys = []

    def fake_exec(b, sym, tok, qty, side, widen=1.0):
        qtys.append(qty)
        return {"state": "filled", "avg_price": 110.0, "ltp": 110.0}

    bot._execute = fake_exec
    bot.exit_position("stop")
    assert qtys == [30]


def test_exit_never_blocked_by_symbol_format_mismatch():
    """A position that never matched the broker's book must still be sellable."""
    bot = Trader()
    bot.kotak = FakeKotak([row("SOMETHING-ELSE", buy=65)])
    bot.position = live_position(verified=False)
    bot._execute = lambda *a, **k: {"state": "filled", "avg_price": 110.0, "ltp": 110.0}
    assert bot.exit_position("stop")["ok"] is True
    assert bot.live_trades[0]["pnl"] == pytest.approx(650.0)


# ---------------- unresolved states need a human ----------------
def test_fatal_state_blocks_start_until_acknowledged():
    bot = Trader()
    bot._fatal("ENTRY STATUS UNRESOLVED")
    assert bot.start()["ok"] is False
    # persists across a restart
    again = Trader()
    assert again.manual_intervention
    again.ack_halt()
    assert again.start()["ok"] is True
    again.stop()


def test_ack_halt_can_clear_local_position_without_orders():
    bot = Trader()
    bot.position = live_position()
    bot._fatal("verify")
    sold = []
    bot._execute = lambda *a, **k: sold.append(1)
    bot.ack_halt(clear_position=True)
    assert bot.position is None and sold == [] and bot.manual_intervention == ""
