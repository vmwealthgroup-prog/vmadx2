"""Position sizing: fixed lots by default, optionally sized so a stop-out costs a fixed rupee amount."""


def compute_lots(*, lots: int, lot_size: int, risk_per_trade_rs: float = 0.0, max_lots: int = 5,
                 spot=None, stop=None, delta: float = 0.5, premium=None,
                 max_premium_outlay_rs: float = 0.0, require_premium: bool = False):
    """Return (lots_to_trade, note). 0 lots means SKIP the trade (never forced up to 1).

    risk_per_trade_rs > 0 : lots = floor(risk / (|spot-stop| * delta * lot_size)). The underlying stop
        distance times delta is an estimate of the option loss at the stop, NOT a guarantee
        (gaps, theta and IV move the premium too).
    max_lots              : hard cap, applies to fixed and risk-sized lots.
    max_premium_outlay_rs : caps lots so premium * lot_size * lots stays under this amount.
    require_premium       : fail closed when the outlay cap is set but no premium is known (LIVE).
    """
    notes = []
    max_lots = max(1, int(max_lots))
    n = max(1, int(lots))

    if risk_per_trade_rs and risk_per_trade_rs > 0:
        dist = abs(float(spot) - float(stop)) if spot is not None and stop is not None else 0.0
        if dist <= 0 or delta <= 0 or lot_size <= 0:
            return 0, "cannot size by risk: stop distance unknown"
        per_lot = dist * delta * lot_size
        n = int(risk_per_trade_rs // per_lot)
        if n < 1:
            return 0, (f"1 lot risks about Rs {per_lot:,.0f} (stop {dist:.0f} pts x delta {delta} x {lot_size}), "
                       f"above the Rs {risk_per_trade_rs:,.0f} risk budget")
        notes.append(f"risk-sized to {n} lot(s) (about Rs {per_lot:,.0f}/lot at the stop)")

    if n > max_lots:
        notes.append(f"capped {n} -> {max_lots} lot(s)")
        n = max_lots

    if max_premium_outlay_rs and max_premium_outlay_rs > 0:
        if premium is None or premium <= 0:
            if require_premium:
                return 0, "premium unknown; cannot enforce the max premium outlay"
            notes.append("premium outlay cap not enforced (no quote)")
        else:
            cap = int(max_premium_outlay_rs // (float(premium) * lot_size))
            if cap < 1:
                return 0, (f"1 lot costs Rs {premium * lot_size:,.0f} premium, above the "
                           f"Rs {max_premium_outlay_rs:,.0f} outlay cap")
            if cap < n:
                notes.append(f"premium outlay cap {n} -> {cap} lot(s)")
                n = cap
    return n, "; ".join(notes)
