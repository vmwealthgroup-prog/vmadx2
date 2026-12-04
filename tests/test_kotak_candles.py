import pandas as pd
import pytest

from broker.kotak_neo import KotakNeo


class FakeHistoricalClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def historical_data(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def test_kotak_historical_candles_parse_ist_and_deduplicate():
    client = FakeHistoricalClient({
        "status": "success",
        "data": {"candles": [
            ["2026-12-03T09:15:00+0530", 25000, 25020, 24990, 25010, 1000, 0],
            ["2026-12-03T09:20:00+0530", 25010, 25030, 25000, 25020, 1200, 0],
            ["2026-12-03T09:20:00+0530", 25010, 25030, 25000, 25021, 1200, 0],
        ]},
    })
    adapter = KotakNeo({"consumer_key": "test"})
    adapter.data_client = lambda: client

    df = adapter.candles(
        {"kotak": "Nifty 50", "ktok": ["26000"]},
        "5m",
    )

    assert len(df) == 2
    assert str(df.index.tz) == "Asia/Kolkata"
    assert list(df.columns) == ["open", "high", "low", "close"]
    assert df.iloc[-1]["close"] == 25021
    assert client.calls[0]["neosymbol"] == "nse_cm|26000"


def test_kotak_historical_candle_api_error_is_reported():
    client = FakeHistoricalClient({
        "status": "ERROR",
        "fault": {"code": 422, "message": "Invalid neosymbol"},
    })
    adapter = KotakNeo({"consumer_key": "test"})
    adapter.data_client = lambda: client

    with pytest.raises(RuntimeError, match="Invalid neosymbol"):
        adapter.candles(
            {"kotak": "Nifty 50", "ktok": ["26000"]},
            "5m",
        )
