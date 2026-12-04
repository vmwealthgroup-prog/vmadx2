"""Regression tests for the 'ADX rising' filter.

Before the fix the filter compared only candles BEFORE the signal candle, so a signal could fire
while ADX was falling on the signal candle itself (6 of 6 in a synthetic sweep).
"""
import numpy as np
import pandas as pd
import pytest

import config
import strategy.adx_strategy as strat


def crafted(adx_tail, cross_at_last=True, n=40):
    """Indicator frame with a DI cross on the last candle and the given ADX tail values."""
    idx = pd.date_range("2026-12-01 09:15", periods=n, freq="5min", tz="Asia/Kolkata")
    adx = np.full(n, 18.0)
    adx[-len(adx_tail):] = adx_tail
    plus = np.full(n, 10.0)
    minus = np.full(n, 20.0)
    plus[-1], minus[-1] = 25.0, 15.0           # bullish cross on the last candle
    close = np.full(n, 25000.0)
    return pd.DataFrame({"open": close, "high": close + 5, "low": close - 5, "close": close,
                         "ATR": 20.0, "PLUS_DI": plus, "MINUS_DI": minus, "ADX": adx}, index=idx)


def run(monkeypatch, adx_tail):
    ind = crafted(adx_tail)
    monkeypatch.setattr(strat, "compute_indicators", lambda df, *a, **k: ind)
    return strat.evaluate(ind[["open", "high", "low", "close"]], dict(config.DEFAULT_SETTINGS))


def test_signal_fires_when_adx_rises_through_signal_candle(monkeypatch):
    ev = run(monkeypatch, [20.0, 20.5, 21.0, 21.8])         # ... 20.5 < 21.0 < 21.8
    assert ev["signal"] == "CE" and ev["adx_rising"] is True


def test_no_signal_when_adx_falls_on_the_signal_candle(monkeypatch):
    # Old logic: 21.0 > 20.5 > 20.0 -> qualified (bug). New logic: last candle 21.5 < 21.0? no -> falls.
    ev = run(monkeypatch, [20.0, 20.5, 22.0, 21.5])
    assert ev["signal"] is None
    assert ev["adx_rising"] is False
    assert "rising" in ev["reason"]


def test_flat_adx_does_not_qualify(monkeypatch):
    assert run(monkeypatch, [21.0, 21.0, 21.0, 21.0])["signal"] is None


def test_second_rising_comparison_is_required(monkeypatch):
    # last > previous, but previous < the one before: only 1 rising step
    assert run(monkeypatch, [20.0, 21.5, 21.0, 21.4])["signal"] is None


def test_adx_below_threshold_or_in_exit_zone_still_rejected(monkeypatch):
    assert run(monkeypatch, [15.0, 16.0, 17.0, 18.0])["signal"] is None      # < 20
    assert run(monkeypatch, [33.0, 34.0, 35.0, 36.0])["signal"] is None      # >= 35 exit zone
