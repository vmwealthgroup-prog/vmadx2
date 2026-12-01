
import pytest

from broker.kotak_neo import KotakNeo


class FakeKotakClient:
    def __init__(self, order_row):
        self.order_row = order_row

    def order_report(self):
        return [self.order_row]


def make_adapter(row):
    adapter = KotakNeo({})
    adapter.logged_in = True
    adapter.client = FakeKotakClient(row)
    adapter._need = lambda: None
    return adapter


def test_complete_order_returns_full_fill():
    adapter = make_adapter({
        "nOrdNo": "1001",
        "ordSt": "complete",
        "qty": "65",
        "fldQty": "65",
        "unFldSz": "0",
        "avgPrc": "125.50",
    })

    result = adapter.order_status("1001", wait_seconds=0.1)

    assert result["status"] == "complete"
    assert result["quantity"] == 65
    assert result["filled_quantity"] == 65
    assert result["unfilled_quantity"] == 0
    assert result["avg_price"] == 125.50


def test_partial_order_returns_partial_quantity():
    adapter = make_adapter({
        "nOrdNo": "1002",
        "ordSt": "open",
        "qty": "65",
        "fldQty": "25",
        "unFldSz": "40",
        "avgPrc": "125.50",
    })

    result = adapter.order_status("1002", wait_seconds=0.1)

    assert result["status"] == "open"
    assert result["quantity"] == 65
    assert result["filled_quantity"] == 25
    assert result["unfilled_quantity"] == 40


def test_rejected_order_returns_reason():
    adapter = make_adapter({
        "nOrdNo": "1003",
        "ordSt": "rejected",
        "qty": "65",
        "fldQty": "0",
        "unFldSz": "65",
        "rejRsn": "Insufficient margin",
    })

    result = adapter.order_status("1003", wait_seconds=0.1)

    assert result["status"] == "rejected"
    assert result["filled_quantity"] == 0
    assert result["reason"] == "Insufficient margin"


def test_missing_quantity_fields_return_none():
    adapter = make_adapter({
        "nOrdNo": "1004",
        "ordSt": "complete",
        "avgPrc": "125.50",
    })

    result = adapter.order_status("1004", wait_seconds=0.1)

    assert result["status"] == "complete"
    assert result["quantity"] is None
    assert result["filled_quantity"] is None
    assert result["unfilled_quantity"] is None


def test_unknown_order_returns_unknown():
    adapter = make_adapter({
        "nOrdNo": "9999",
        "ordSt": "open",
    })

    result = adapter.order_status("1005", wait_seconds=0.1)

    assert result["status"] == "unknown"
