import numpy as np
import pandas as pd
import pytest

import backtest as bt
import config
from strategy.adx_strategy import compute_indicators, evaluate

S = dict(config.DEFAULT_SETTINGS, lot_size=65, lots=1)


def day_index(day, n=75, start="09:15"):
    return pd.date_range(f"{day} {start}", periods=n, freq="5min", tz="Asia/Kolkata")


def flat_df(days=("2026-12-01", "2026-12-02"), price=25000.0):
    idx = day_index(days[0]).append(day_index(days[1])) if len(days) == 2 else day_index(days[0])
    return pd.DataFrame({"open": price, "high": price + 5, "low": price - 5, "close": price}, index=idx)


@pytest.fixture
def scripted(monkeypatch):
    """Replace the strategy with a script: {candle_position: (signal, bull_trend)}."""
    script = {}

    def fake_eval(df_slice, s, indicators=None):
        i = len(df_slice) - 1
        row = df_slice.iloc[-1]
        sig, bull = script.get(i, (None, True))
        # The signal candle is modelled 100 points wide so the initial stop (its low/high) sits well
        # away from the flat test candles; tests that need a stop hit move price through it explicitly.
        return {"signal": sig, "reason": "", "time": str(df_slice.index[-1]), "price": float(row["close"]),
                "open": float(row["open"]), "high": float(row["high"]) + 100, "low": float(row["low"]) - 100,
                "atr": 20.0, "bull_trend": bull}

    monkeypatch.setattr(bt, "evaluate", fake_eval)
    monkeypatch.setattr(bt, "compute_indicators", lambda df, **k: pd.DataFrame(index=df.index))
    return script


def test_entry_is_next_candle_open_not_signal_close(scripted):
    df = flat_df()
    df.iloc[41, df.columns.get_loc("close")] = 25010.0      # signal candle closes at 25010
    df.iloc[42, df.columns.get_loc("open")] = 25030.0       # next open is worse
    scripted[41] = ("CE", True)
    trades = bt.run(df, S)
    assert len(trades) == 1
    # Entered at the NEXT open (25030), held flat to the 15:15 square-off at 25000 -> exactly -30 points.
    # (Entering at the signal close, 25010, would give -10.)
    assert trades[0]["points"] == pytest.approx(-30.0)


def test_gap_through_stop_fills_at_open_not_stop(scripted):
    df = flat_df()
    scripted[41] = ("CE", True)                              # stop = signal low - 100 = 24895
    for col, v in (("open", 24800.0), ("high", 24805.0), ("low", 24790.0), ("close", 24800.0)):
        df.iloc[44, df.columns.get_loc(col)] = v             # gaps down THROUGH the stop
    t = bt.run(df, S)[0]
    assert t["why"] == "stop"
    assert t["points"] == pytest.approx(-200.0)              # filled at the 24800 open, not at the 24895 stop (-105)


def test_entry_outside_window_is_skipped(scripted):
    df = flat_df()
    late = list(df.index).index(df.index[df.index.strftime("%H:%M") == "14:50"][0])
    scripted[late - 1] = ("CE", True)                        # would enter at 14:50 > 14:45
    assert bt.run(df, S) == []


def test_no_overnight_signal_on_last_candle_of_day(scripted):
    df = flat_df()
    scripted[74] = ("CE", True)                              # last candle of day 1
    assert bt.run(df, S) == []


def test_position_is_closed_at_square_off_open(scripted):
    df = flat_df()
    scripted[41] = ("CE", True)
    trades = bt.run(df, S)
    assert trades[0]["why"] == "square-off"
    assert trades[0]["exit"].startswith("2026-12-01 15:15")


def test_di_reverse_exits_at_next_open(scripted):
    df = flat_df()
    scripted[41] = ("CE", True)
    scripted[45] = (None, False)                             # trend flips on candle 45 close
    df.iloc[46, df.columns.get_loc("open")] = 24990.0
    trades = bt.run(df, S)
    assert trades[0]["why"] == "DI reverse"
    assert trades[0]["points"] == pytest.approx(-10.0)       # next candle's open 24990 vs entry 25000


def test_max_trades_per_day_enforced(scripted):
    df = flat_df()
    for k in (41, 45, 49, 53, 57):
        scripted[k] = ("CE", True)
    scripted.update({43: (None, False), 47: (None, False), 51: (None, False), 55: (None, False)})
    s = dict(S, max_trades_per_day=2)
    day1 = [t for t in bt.run(df, s) if t["day"].isoformat() == "2026-12-01"]
    assert len(day1) == 2


def test_costs_reduce_pnl_and_stt_is_sell_side_only():
    c = dict(config.COSTS)
    only_buy_side = bt.option_costs(100.0, 0.0, 65, {**c, "brokerage_per_order": 0.0})
    with_sell = bt.option_costs(100.0, 100.0, 65, {**c, "brokerage_per_order": 0.0})
    assert with_sell > only_buy_side
    sell_val = 100.0 * 65
    stt = sell_val * c["stt_sell_pct"] / 100
    assert stt == pytest.approx(9.75)                         # 0.15% of ₹6,500
    assert config.COSTS["stt_sell_pct"] == 0.15


def test_net_below_gross_after_slippage_and_charges(scripted):
    df = flat_df()
    df.iloc[41:, df.columns.get_loc("high")] += 30
    scripted[41] = ("CE", True)
    t = bt.run(df, S)[0]
    assert t["net_rs"] < t["gross_rs"] and t["slippage_rs"] > 0 and t["charges_rs"] > 0


def test_summary_metrics():
    trades = [{"net_rs": 100, "gross_rs": 120, "slippage_rs": 10, "charges_rs": 10, "points": 5},
              {"net_rs": -50, "gross_rs": -30, "slippage_rs": 10, "charges_rs": 10, "points": -3},
              {"net_rs": -70, "gross_rs": -50, "slippage_rs": 10, "charges_rs": 10, "points": -4}]
    m = bt.summarize(trades)
    assert m["net_rs"] == -20 and m["trades"] == 3 and m["max_drawdown_rs"] == 120
    assert m["profit_factor"] == pytest.approx(100 / 120, abs=0.01)


def test_oos_split_is_chronological_by_whole_days():
    df = flat_df()
    a, b = bt.split_oos(df, 0.5)
    assert a.index.max() < b.index.min()
    assert set(a.index.date).isdisjoint(set(b.index.date))


# ---------------- precomputed indicators are equivalent (and the backtest is fast) ----------------
def test_evaluate_with_precomputed_indicators_matches_recomputation():
    rng = np.random.default_rng(5)
    n = 400
    idx = pd.date_range("2026-01-01 09:15", periods=n, freq="5min", tz="Asia/Kolkata")
    close = 22000 + np.cumsum(rng.normal(0, 7, n))
    df = pd.DataFrame({"open": close + rng.normal(0, 1, n), "high": close + 5, "low": close - 5, "close": close}, index=idx)
    ind = compute_indicators(df)
    for i in range(60, n, 7):
        a = evaluate(df.iloc[: i + 1], config.DEFAULT_SETTINGS)
        b = evaluate(df.iloc[: i + 1], config.DEFAULT_SETTINGS, indicators=ind.iloc[: i + 1])
        a.pop("indicators"), b.pop("indicators")
        assert a == b
