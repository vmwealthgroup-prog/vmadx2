import datetime as dt

import pytest

import config
import engine.trader as trader_module
from engine.trader import IST, Trader


def qualifying_signal():
    return {
        "signal": "CE",
        "reason": "test crossover with ADX confirmation",
        "time": "2026-12-04 10:00:00+05:30",
        "price": 25000.0,
        "high": 25020.0,
        "low": 24980.0,
        "atr": 25.0,
        "bull_trend": True,
    }


def test_paper_entry_and_exit_create_completed_orders(tmp_path, monkeypatch):
    monkeypatch.setattr(trader_module, "TRADES_CSV", str(tmp_path / "trades.csv"))
    bot = Trader()

    bot.enter_position(qualifying_signal())

    assert bot.live is False
    assert bot.position is not None
    assert bot.position["mode"] == "PAPER"
    assert bot.position["order_no"].startswith("PAPER-")

    entry = bot.paper.order_status(bot.position["order_no"])
    assert entry["status"] == "complete"
    assert entry["filled_quantity"] == bot.position["qty"]

    result = bot.exit_position("test exit")
    assert result["ok"] is True
    assert bot.position is None
    assert len(bot.paper_trades) == 1
    assert bot.paper_trades[0]["mode"] == "PAPER"
    assert (tmp_path / "trades.csv").exists()


def test_tick_routes_qualifying_signal_to_paper_broker(monkeypatch):
    fixed_now = dt.datetime(2026, 12, 4, 10, 0, tzinfo=IST)
    monkeypatch.setattr(trader_module, "now_ist", lambda: fixed_now)
    bot = Trader()
    monkeypatch.setattr(bot, "refresh_data", lambda: qualifying_signal())
    monkeypatch.setattr(bot, "update_spot", lambda **_kwargs: None)

    bot.tick(refresh_data=True)

    assert bot.position is not None
    assert bot.position["mode"] == "PAPER"
    assert bot.position["order_no"].startswith("PAPER-")


def test_kotak_selection_does_not_silently_fallback_to_yahoo(monkeypatch):
    bot = Trader()
    bot.settings["data_source"] = "KOTAK"

    def fail_kotak(*_args, **_kwargs):
        raise RuntimeError("consumer key missing")

    def yahoo_must_not_run(*_args, **_kwargs):
        pytest.fail("Yahoo fallback must not run when KOTAK is selected")

    monkeypatch.setattr(bot.kotak, "candles", fail_kotak)
    monkeypatch.setattr(trader_module, "get_candles", yahoo_must_not_run)

    with pytest.raises(RuntimeError, match="Yahoo fallback disabled"):
        bot._candles()

    assert bot.data_source == "KOTAK ERROR"
    assert "consumer key missing" in bot.data_note


def test_execution_defaults_to_paper_mode():
    bot = Trader()
    assert bot.live is False
    assert bot.broker() is bot.paper
