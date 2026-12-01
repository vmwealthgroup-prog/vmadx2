from threading import RLock

from engine.trader import Trader


def make_trader(mode, entry_premium=100.0, qty=2):
    trader = Trader.__new__(Trader)
    trader.lock = RLock()
    trader.position = {
        "mode": mode,
        "side": "CE",
        "symbol": "NIFTY TEST CE",
        "qty": qty,
        "entry_time": "2026-12-01 10:00:00",
        "entry_underlying": 100.0,
        "entry_premium": entry_premium,
        "ltp_underlying": 100.0,
        "ltp_premium": entry_premium,
    }
    trader.kotak = object()
    trader.paper = object()
    trader.last_eval = {"price": 110.0}
    trader.trades = []
    trader.paper_trades = []
    trader.live_trades = []
    trader.paper_day_pnl = 0.0
    trader.live_day_pnl = 0.0
    trader.day_pnl = 0.0
    trader.settings = {"paper_delta": 0.5}
    trader._save_trade = lambda trade: None
    trader.event = lambda *args, **kwargs: None
    return trader


def test_paper_pnl_uses_paper_delta_when_premium_missing():
    trader = make_trader("PAPER", entry_premium=None)
    pnl = trader._pnl(trader.position, None, 110.0)
    assert pnl == 10.0


def test_live_pnl_is_unavailable_when_option_price_missing():
    trader = make_trader("LIVE", entry_premium=100.0)
    pnl = trader._pnl(trader.position, None, 110.0)
    assert pnl is None


def test_live_pnl_uses_actual_option_premium():
    trader = make_trader("LIVE", entry_premium=100.0)
    pnl = trader._pnl(trader.position, 110.0, 110.0)
    assert pnl == 20.0


def test_paper_exit_updates_only_paper_realised_pnl():
    trader = make_trader("PAPER", entry_premium=None)
    trader._execute = lambda *args, **kwargs: {
        "state": "filled", "avg_price": None, "ltp": None
    }

    result = trader.exit_position("test")

    assert result["ok"] is True
    assert trader.paper_day_pnl == 10.0
    assert trader.live_day_pnl == 0.0
    assert trader.day_pnl == 10.0
    assert len(trader.paper_trades) == 1
    assert trader.live_trades == []


def test_live_exit_updates_only_live_realised_pnl():
    trader = make_trader("LIVE", entry_premium=100.0)
    trader._execute = lambda *args, **kwargs: {
        "state": "filled", "avg_price": 110.0, "ltp": 111.0
    }

    result = trader.exit_position("test")

    assert result["ok"] is True
    assert trader.live_day_pnl == 20.0
    assert trader.paper_day_pnl == 0.0
    assert trader.day_pnl == 20.0
    assert len(trader.live_trades) == 1
    assert trader.paper_trades == []


def test_live_exit_does_not_use_ltp_as_actual_fill_price():
    trader = make_trader("LIVE", entry_premium=100.0)
    trader._execute = lambda *args, **kwargs: {
        "state": "filled", "avg_price": None, "ltp": 111.0
    }

    result = trader.exit_position("test")

    assert result["ok"] is True
    assert trader.live_day_pnl == 0.0
    assert trader.paper_day_pnl == 0.0
    assert trader.live_trades[0]["pnl"] is None
