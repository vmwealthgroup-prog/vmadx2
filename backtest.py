"""Backtest of the ADX/DI rules on the UNDERLYING with realistic execution assumptions.

This is a PROXY, not an options backtest: option P&L is modelled as delta x underlying move on an
assumed premium (default 0.5% of spot) with slippage and Indian F&O charges. It cannot see theta,
IV changes or real spreads, so treat results as an upper bound and validate in PAPER mode.

Execution model (all deliberately conservative vs. the old version):
  * signal on candle i's CLOSE -> entry at candle i+1's OPEN (never at the signal candle's close)
  * entry only inside trade_start..no_new_entry_after, never overnight
  * stop is checked on every candle's high/low including the entry candle; gaps fill at the open
  * DI-reversal exits execute at the next candle's open
  * everything is flat from square_off_time; max trades/day and daily loss cap are enforced
  * slippage (% of premium, each side) and charges (config.COSTS) are deducted

Usage:
  python backtest.py --underlying NIFTY --tf 5m
  python backtest.py --csv my_5m_history.csv --oos-split 0.7 --sweep
CSV columns: time,open,high,low,close (time must include the timezone or be IST).
"""
import argparse
import datetime as dt
import itertools

import pandas as pd

import config
from strategy.adx_strategy import compute_indicators, evaluate, get_gap_aware_exit_price, stop_hit, update_trailing_stop

MIN_PREMIUM = 0.05


def _hhmm(text: str) -> dt.time:
    h, m = str(text).split(":")
    return dt.time(int(h), int(m))


def option_costs(entry_prem: float, exit_prem: float, qty: int, costs: dict | None = None) -> float:
    """Round-trip charges for buying then selling an option (rupees)."""
    c = costs or config.COSTS
    buy, sell = entry_prem * qty, exit_prem * qty
    brokerage = 2 * c["brokerage_per_order"]
    stt = sell * c["stt_sell_pct"] / 100
    exch = (buy + sell) * c["exchange_txn_pct"] / 100
    sebi = (buy + sell) * c["sebi_pct"] / 100
    stamp = buy * c["stamp_buy_pct"] / 100
    gst = (brokerage + exch + sebi) * c["gst_pct"] / 100
    return brokerage + stt + exch + sebi + stamp + gst


def _close_trade(pos, exit_underlying, exit_time, why, qty, delta, premium_pct, slippage_pct, costs):
    direction = 1 if pos["side"] == "CE" else -1
    pts = (exit_underlying - pos["entry_underlying"]) * direction
    entry_prem = premium_pct / 100 * pos["entry_underlying"]
    exit_prem = max(entry_prem + delta * pts, MIN_PREMIUM)
    gross = (exit_prem - entry_prem) * qty
    slip = (entry_prem + exit_prem) * slippage_pct / 100 * qty
    fees = option_costs(entry_prem, exit_prem, qty, costs)
    return {"side": pos["side"], "entry": str(pos["t"]), "exit": str(exit_time), "points": round(pts, 2),
            "gross_rs": round(gross, 2), "slippage_rs": round(slip, 2), "charges_rs": round(fees, 2),
            "net_rs": round(gross - slip - fees, 2), "why": why, "day": pos["t"].date()}


def run(df: pd.DataFrame, s: dict, *, lots: int | None = None, lot_size: int | None = None,
        premium_pct: float = 0.5, slippage_pct: float = 1.0, delta: float | None = None,
        costs: dict | None = None, start: int = 40) -> list:
    """Simulate the strategy over `df` (closed candles, tz-aware index). Returns a list of trades."""
    lots = int(lots if lots is not None else s["lots"])
    qty = lots * int(lot_size if lot_size is not None else s["lot_size"])
    delta = float(delta if delta is not None else s["paper_delta"])
    t_start, t_last, t_sq = _hhmm(s["trade_start"]), _hhmm(s["no_new_entry_after"]), _hhmm(s["square_off_time"])
    max_trades, max_loss = int(s["max_trades_per_day"]), abs(float(s["max_daily_loss"]))
    ind = compute_indicators(df, di_length=int(s["di_length"]), adx_length=int(s["adx_length"]),
                             atr_length=int(s["atr_length"]))
    n = len(df)
    trades, pos, pending = [], None, None
    day_trades, day_pnl = {}, {}

    def close(i, px, why):
        nonlocal pos
        tr = _close_trade(pos, px, df.index[i], why, qty, delta, premium_pct, slippage_pct, costs)
        trades.append(tr)
        day_pnl[tr["day"]] = day_pnl.get(tr["day"], 0.0) + tr["net_rs"]
        pos = None

    for i in range(start, n):
        ts, day = df.index[i], df.index[i].date()
        row = df.iloc[i]
        same_day_next = i + 1 < n and df.index[i + 1].date() == day

        # 1) pending entry fills at THIS candle's open
        if pending and pos is None:
            if pending["day"] == day and ts.time() <= t_last:
                pos = {"side": pending["side"], "entry_underlying": float(row["open"]), "best_price": float(row["open"]),
                       "stop": pending["stop"], "tsl_active": False, "t": ts, "exit_at_open": None}
                day_trades[day] = day_trades.get(day, 0) + 1
            pending = None

        # 2) manage the open position on this candle
        if pos:
            if pos["exit_at_open"]:
                close(i, float(row["open"]), pos["exit_at_open"])
            elif ts.time() >= t_sq:
                close(i, float(row["open"]), "square-off")
            elif stop_hit(pos, float(row["high"]), float(row["low"])):
                px = get_gap_aware_exit_price(pos, float(row["open"]), float(row["high"]), float(row["low"]))
                close(i, px, "stop")
            elif not same_day_next:
                close(i, float(row["close"]), "EOD")

        ev = evaluate(df.iloc[: i + 1], s, indicators=ind.iloc[: i + 1])
        if pos:
            update_trailing_stop(pos, float(row["high"]), float(row["low"]), ev["atr"], s)
            if s["exit_on_di_reverse"] and ((pos["side"] == "CE") != ev["bull_trend"]):
                pos["exit_at_open"] = "DI reverse"
            continue

        # 3) new signal -> queue an entry for the NEXT candle's open
        if not ev["signal"] or not same_day_next:
            continue
        entry_ts = df.index[i + 1]
        if not (t_start <= entry_ts.time() <= t_last):
            continue
        if day_trades.get(day, 0) >= max_trades or day_pnl.get(day, 0.0) <= -max_loss:
            continue
        stop = ev["low"] if ev["signal"] == "CE" else ev["high"]
        pending = {"side": ev["signal"], "stop": stop, "day": day}
    return trades


def summarize(trades: list) -> dict:
    if not trades:
        return {"trades": 0}
    net = [t["net_rs"] for t in trades]
    wins = [x for x in net if x > 0]
    losses = [x for x in net if x <= 0]
    equity, peak, max_dd = 0.0, 0.0, 0.0
    for x in net:
        equity += x
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        "trades": len(trades),
        "net_rs": round(sum(net), 2),
        "gross_rs": round(sum(t["gross_rs"] for t in trades), 2),
        "costs_rs": round(sum(t["slippage_rs"] + t["charges_rs"] for t in trades), 2),
        "net_points": round(sum(t["points"] for t in trades), 2),
        "win_rate": round(len(wins) / len(trades), 3),
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else float("inf"),
        "expectancy_rs": round(sum(net) / len(net), 2),
        "avg_win_rs": round(sum(wins) / len(wins), 2) if wins else 0.0,
        "avg_loss_rs": round(sum(losses) / len(losses), 2) if losses else 0.0,
        "max_drawdown_rs": round(max_dd, 2),
    }


def split_oos(df: pd.DataFrame, frac: float):
    """Chronological split by whole days: first `frac` in-sample, rest out-of-sample."""
    days = sorted(set(df.index.date))
    cut = days[max(1, min(len(days) - 1, int(len(days) * frac)))]
    return df[df.index.date < cut], df[df.index.date >= cut]


def _fmt(label: str, m: dict) -> str:
    if not m.get("trades"):
        return f"{label:<14} no trades"
    return (f"{label:<14} trades={m['trades']:<4} net=₹{m['net_rs']:>10,.0f} (gross ₹{m['gross_rs']:,.0f}, "
            f"costs ₹{m['costs_rs']:,.0f})  win={m['win_rate']:.0%}  PF={m['profit_factor']}  "
            f"exp=₹{m['expectancy_rs']:,.0f}/trade  maxDD=₹{m['max_drawdown_rs']:,.0f}")


def load_csv(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    df.columns = [c.strip().lower() for c in df.columns]
    df["time"] = pd.to_datetime(df["time"])
    if df["time"].dt.tz is None:
        df["time"] = df["time"].dt.tz_localize("Asia/Kolkata")
    return df.set_index("time").sort_index()[["open", "high", "low", "close"]].astype(float)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--underlying", default="NIFTY", choices=list(config.UNDERLYINGS))
    ap.add_argument("--tf", default="5m")
    ap.add_argument("--csv", help="OHLC csv (time,open,high,low,close) instead of Yahoo")
    ap.add_argument("--adx", type=float, default=20)
    ap.add_argument("--atr-mult", type=float, default=2.0)
    ap.add_argument("--lots", type=int, default=1)
    ap.add_argument("--premium-pct", type=float, default=0.5, help="assumed option premium as %% of spot")
    ap.add_argument("--slippage-pct", type=float, default=1.0, help="slippage per side, %% of premium")
    ap.add_argument("--oos-split", type=float, default=0.7, help="fraction of days used in-sample")
    ap.add_argument("--sweep", action="store_true", help="grid over ADX threshold x TSL ATR multiple")
    ap.add_argument("--quiet", action="store_true", help="do not print every trade")
    a = ap.parse_args()
    s = dict(config.DEFAULT_SETTINGS, adx_threshold=a.adx, tsl_distance_atr=a.atr_mult,
             lot_size=config.UNDERLYINGS[a.underlying]["lot"], timeframe=a.tf)
    if a.csv:
        df = load_csv(a.csv)
    else:
        from data.market_data import closed_only, get_candles
        df = closed_only(get_candles(config.UNDERLYINGS[a.underlying]["yf"], a.tf), a.tf)
    kw = dict(lots=a.lots, premium_pct=a.premium_pct, slippage_pct=a.slippage_pct)
    days = len(set(df.index.date))
    print(f"{a.underlying} {a.tf}: {len(df)} candles over {days} days")

    trades = run(df, s, **kw)
    if not a.quiet:
        for t in trades:
            print(f"{t['side']}  {t['entry'][:16]} -> {t['exit'][:16]}  {t['points']:+8.2f} pts  ₹{t['net_rs']:+9.0f}  {t['why']}")
    print()
    print(_fmt("ALL", summarize(trades)))
    if days >= 6:
        ins, oos = split_oos(df, a.oos_split)
        print(_fmt("in-sample", summarize(run(ins, s, **kw))))
        print(_fmt("OUT-of-sample", summarize(run(oos, s, **kw))))
    if a.sweep and days >= 6:
        print("\nSweep (judge by OUT-of-sample, not in-sample; a parameter that only wins in-sample is curve-fit):")
        ins, oos = split_oos(df, a.oos_split)
        for adx, mult in itertools.product([15, 20, 25], [1.5, 2.0, 3.0]):
            ss = dict(s, adx_threshold=adx, tsl_distance_atr=mult)
            i_m, o_m = summarize(run(ins, ss, **kw)), summarize(run(oos, ss, **kw))
            print(f"  ADX>={adx:<3} TSL={mult:<4}  IS: n={i_m.get('trades', 0):<3} ₹{i_m.get('net_rs', 0):>9,.0f}   "
                  f"OOS: n={o_m.get('trades', 0):<3} ₹{o_m.get('net_rs', 0):>9,.0f}")
    n = summarize(trades).get("trades", 0)
    print("\nCaution: underlying-based proxy (delta x move, no theta/IV/real spreads). "
          + (f"Only {n} trades: not statistically meaningful. " if n < 30 else "")
          + "Yahoo intraday history is short; use --csv with longer data. Confirm in PAPER before LIVE.")


if __name__ == "__main__":
    main()
