import pandas as pd

import app as app_module


def test_kotak_test_endpoint_fails_when_candles_fail(monkeypatch):
    monkeypatch.setattr(
        app_module.trader.kotak,
        "index_ltp",
        lambda _name: 25000.0,
    )

    def fail_candles(*_args, **_kwargs):
        raise RuntimeError("Invalid neosymbol")

    monkeypatch.setattr(app_module.trader.kotak, "candles", fail_candles)

    result = app_module.test_kotak()

    assert result["ok"] is False
    assert result["spot_ok"] is True
    assert result["candles_ok"] is False
    assert "Invalid neosymbol" in result["message"]


def test_kotak_test_endpoint_reports_success_when_both_feeds_work(monkeypatch):
    monkeypatch.setattr(
        app_module.trader.kotak,
        "index_ltp",
        lambda _name: 25000.0,
    )
    candles = pd.DataFrame(
        {"open": [24990.0], "high": [25010.0], "low": [24980.0], "close": [25000.0]},
        index=pd.DatetimeIndex(["2026-12-03T09:15:00+05:30"]),
    )
    monkeypatch.setattr(
        app_module.trader.kotak,
        "candles",
        lambda *_args, **_kwargs: candles,
    )

    result = app_module.test_kotak()

    assert result["ok"] is True
    assert result["spot_ok"] is True
    assert result["candles_ok"] is True
