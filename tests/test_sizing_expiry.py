import datetime as dt

import pytest

from broker.kotak_neo import ExpiryRuleError, KotakNeo, parse_expiry
from engine.sizing import compute_lots
from engine.trader import Trader
from tests.test_state_reconcile import FakeKotak, sig


# ---------------- sizing ----------------
def test_fixed_lots_by_default():
    assert compute_lots(lots=2, lot_size=65)[0] == 2


def test_risk_sizing_floors_to_whole_lots():
    # stop 20 pts x delta 0.5 x 65 = Rs 650 per lot; Rs 2,000 budget -> 3 lots
    n, note = compute_lots(lots=1, lot_size=65, risk_per_trade_rs=2000, spot=25000, stop=24980, delta=0.5)
    assert n == 3 and "risk-sized" in note


def test_risk_sizing_skips_when_one_lot_exceeds_budget():
    n, note = compute_lots(lots=1, lot_size=65, risk_per_trade_rs=500, spot=25000, stop=24980, delta=0.5)
    assert n == 0 and "above" in note                       # never forced up to 1 lot


def test_risk_sizing_needs_a_stop_distance():
    assert compute_lots(lots=1, lot_size=65, risk_per_trade_rs=1000, spot=25000, stop=25000)[0] == 0
    assert compute_lots(lots=1, lot_size=65, risk_per_trade_rs=1000)[0] == 0


def test_max_lots_caps_risk_sized_and_fixed():
    n, note = compute_lots(lots=1, lot_size=65, risk_per_trade_rs=50000, spot=25000, stop=24990, max_lots=4)
    assert n == 4 and "capped" in note
    assert compute_lots(lots=9, lot_size=65, max_lots=5)[0] == 5


def test_premium_outlay_cap():
    # premium 150 x 65 = Rs 9,750 per lot; cap Rs 20,000 -> 2 lots
    n, _ = compute_lots(lots=5, lot_size=65, max_premium_outlay_rs=20000, premium=150.0, max_lots=5)
    assert n == 2
    assert compute_lots(lots=1, lot_size=65, max_premium_outlay_rs=5000, premium=150.0)[0] == 0


def test_premium_cap_fails_closed_for_live_without_quote():
    assert compute_lots(lots=1, lot_size=65, max_premium_outlay_rs=20000, premium=None, require_premium=True)[0] == 0
    n, note = compute_lots(lots=1, lot_size=65, max_premium_outlay_rs=20000, premium=None, require_premium=False)
    assert n == 1 and "not enforced" in note


# ---------------- expiry selection ----------------
class FakeClient:
    def __init__(self, rows):
        self.rows = rows

    def search_scrip(self, **kw):
        return self.rows


def scrip(expiry, name="NIFTY", lot=65, sym="X"):
    return {"pSymbolName": name, "pExpiryDate": expiry, "pTrdSymbol": f"{name}{expiry}25000CE",
            "pSymbol": sym or expiry, "lLotSize": str(lot)}


def adapter(rows):
    k = KotakNeo({})
    k.logged_in, k.client, k._need = True, FakeClient(rows), lambda: None
    return k


TODAY = dt.date(2026, 12, 1)    # an expiry day: first row expires today


def test_parse_expiry_formats():
    assert parse_expiry("25DEC2026") == dt.date(2026, 12, 25)
    assert parse_expiry("25Dec2026") == dt.date(2026, 12, 25)
    assert parse_expiry("2026-12-25") == dt.date(2026, 12, 25)
    assert parse_expiry("1764054000") is None and parse_expiry("") is None


def test_default_zero_min_days_picks_todays_expiry():
    k = adapter([scrip("08DEC2026"), scrip("01DEC2026"), scrip("29DEC2026")])
    assert k.find_option("NIFTY", 25000, "CE", min_days=0, today=TODAY)["expiry_date"] == "2026-12-01"


def test_min_days_one_rolls_off_expiry_day_to_next_week():
    k = adapter([scrip("08DEC2026"), scrip("01DEC2026"), scrip("29DEC2026")])
    opt = k.find_option("NIFTY", 25000, "CE", min_days=1, today=TODAY)
    assert opt["expiry_date"] == "2026-12-08" and opt["dte"] == 7


def test_unparseable_expiry_raises_instead_of_guessing():
    k = adapter([scrip("1764054000"), scrip("1764658800")])
    with pytest.raises(ExpiryRuleError, match="Set 'Expiry'"):
        k.find_option("NIFTY", 25000, "CE", today=TODAY)


def test_pinned_expiry_used_when_rows_unparseable():
    k = adapter([scrip("1764658800")])
    opt = k.find_option("NIFTY", 25000, "CE", expiry="08DEC2026", min_days=1, today=TODAY)
    assert opt["expiry_date"] == "2026-12-08"


def test_pinned_expiry_closer_than_min_days_is_rejected():
    k = adapter([scrip("01DEC2026")])
    with pytest.raises(ExpiryRuleError, match="at least 1"):
        k.find_option("NIFTY", 25000, "CE", expiry="01DEC2026", min_days=1, today=TODAY)


def test_expired_contracts_ignored_and_other_underlyings_excluded():
    k = adapter([scrip("24NOV2026"), scrip("08DEC2026", name="NIFTYNXT50"), scrip("15DEC2026")])
    assert k.find_option("NIFTY", 25000, "CE", today=TODAY)["expiry_date"] == "2026-12-15"


# ---------------- engine integration ----------------
class SizingKotak(FakeKotak):
    def __init__(self, premium=100.0, error=None):
        super().__init__([])
        self.premium, self.err = premium, error

    def find_option(self, underlying, strike, opt_type, expiry="", **kw):
        if self.err:
            raise self.err
        return {"trading_symbol": "NIFTY25DEC25000CE", "token": "9", "lot_size": 65,
                "expiry": "25DEC2099", "expiry_date": "2099-12-25", "dte": 9999}

    def ltp(self, token, segment="nse_fo"):
        return self.premium


def filled(qty):
    return {"state": "filled", "filled_quantity": qty, "avg_price": 100.0, "order_no": "A", "status": "complete", "ltp": 100.0}


def test_entry_quantity_is_risk_sized():
    bot = Trader()
    bot.kotak = SizingKotak()
    bot.settings.update(risk_per_trade_rs=2000.0, max_lots=5)
    qtys = []
    bot._execute = lambda b, sym, tok, qty, side, widen=1.0: qtys.append(qty) or filled(qty)
    bot.enter_position(sig())                  # price 25000, stop 24980 -> 3 lots
    assert qtys == [195] and bot.position["qty"] == 195


def test_entry_skipped_when_one_lot_exceeds_risk_budget():
    bot = Trader()
    bot.kotak = SizingKotak()
    bot.settings.update(risk_per_trade_rs=300.0)
    bot._execute = lambda *a, **k: pytest.fail("must not place an order")
    bot.enter_position(sig())
    assert bot.position is None and any("risk budget" in e["msg"] for e in bot.events)


def test_expiry_rule_skips_entry_even_in_paper_mode():
    bot = Trader()
    bot.kotak = SizingKotak(error=ExpiryRuleError("No NIFTY expiry at least 1 day(s) away"))
    bot._execute = lambda *a, **k: pytest.fail("must not place an order")
    bot.enter_position(sig())
    assert bot.position is None and bot.live is False
    assert any("Entry skipped" in e["msg"] for e in bot.events)


def test_default_settings_keep_one_fixed_lot():
    bot = Trader()
    bot.enter_position(sig())
    assert bot.position["qty"] == 65
