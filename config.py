import os
from dotenv import load_dotenv

ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(ENV_PATH)


def env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def secret(key: str, default: str = "") -> str:
    """Environment/.env value first; else the OS credential store IF the optional `keyring` package
    is installed (python -m keyring set vmadx2 KOTAK_MPIN). Lets you keep the MPIN / TOTP secret
    out of the .env file entirely."""
    value = env(key, default)
    if value:
        return value
    try:
        import keyring  # optional dependency
        return (keyring.get_password("vmadx2", key) or "").strip()
    except Exception:  # noqa: BLE001  (not installed / no backend)
        return ""


KOTAK = {
    "environment": env("KOTAK_ENVIRONMENT", "prod"),
    "consumer_key": env("KOTAK_CONSUMER_KEY"),
    "mobile_number": env("KOTAK_MOBILE_NUMBER"),
    "ucc": env("KOTAK_UCC"),
    "mpin": secret("KOTAK_MPIN"),
    "totp_secret": secret("KOTAK_TOTP_SECRET"),
}

ALLOW_LIVE = env("ALLOW_LIVE", "false").lower() == "true"
HOST = env("HOST", "127.0.0.1")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
# Host headers the dashboard answers to (blocks DNS-rebinding). Add names only if you proxy it yourself.
ALLOWED_HOSTS = {h.strip().strip("[]").lower() for h in
                 env("ALLOWED_HOSTS", "127.0.0.1,localhost,[::1]").split(",") if h.strip()}
PORT = int(env("PORT", "8000"))

# Underlyings supported. yf = Yahoo symbol used for candles, step = strike gap.
UNDERLYINGS = {
    # kotak = index name for Kotak quotes; ktok = numeric index tokens tried for Kotak candles
    "NIFTY": {"yf": "^NSEI", "kotak": "Nifty 50", "ktok": ["26000"], "step": 50, "lot": 65},
    "BANKNIFTY": {"yf": "^NSEBANK", "kotak": "Nifty Bank", "ktok": ["26009"], "step": 100, "lot": 30},
    "FINNIFTY": {"yf": "NIFTY_FIN_SERVICE.NS", "kotak": "Nifty Fin Service", "ktok": ["26037"], "step": 50, "lot": 60},
}

# Cost assumptions for the BACKTEST PROXY only (never used for live trading).
# STT on options sell premium is 0.15% from 1 Apr 2026 (NSE circular 31 Mar 2026).
# The other rates are approximate and UNVERIFIED: check your Kotak plan / NSE schedule before trusting results.
COSTS = {
    "as_of": "2026-12-04",
    "brokerage_per_order": 20.0,   # rupees flat per order (verify with your Kotak plan)
    "stt_sell_pct": 0.15,          # % of sell premium value
    "exchange_txn_pct": 0.03503,   # % of premium value, both sides (unverified)
    "sebi_pct": 0.0001,            # % of premium value, both sides (unverified)
    "stamp_buy_pct": 0.003,        # % of buy premium value (unverified)
    "gst_pct": 18.0,               # % on brokerage + exchange + sebi
}

DEFAULT_SETTINGS = {
    "underlying": "NIFTY",
    "timeframe": "5m",          # 1m, 5m, 15m, 30m, 60m
    "data_source": "KOTAK",     # KOTAK (real-time, needs consumer key) or YAHOO (free, ~1 min delay)
    "di_length": 14,
    "adx_length": 14,
    "atr_length": 14,
    "adx_threshold": 20.0,
    "adx_exit_zone": 35.0,
    "adx_rise_bars": 2,
    "cross_window": 3,          # signal allowed up to N candles after the DI cross
    "tsl_activation_atr": 1.0,
    "tsl_distance_atr": 2.0,
    "exit_on_di_reverse": True,
    "lots": 1,
    "lot_size": 65,             # verified against Kotak scrip data when live
    "strike_offset": 0,         # 0 = ATM, -1 = 1 strike ITM, +1 = 1 strike OTM
    "expiry": "",               # blank = nearest allowed expiry; or DDMMMYYYY e.g. 25NOV2026
    "min_days_to_expiry": 1,    # pick the nearest expiry at least this many days away (1 = skip expiry-day 0DTE)
    "risk_per_trade_rs": 0.0,   # 0 = fixed 'lots'; >0 = size lots so a stop-out costs about this many rupees
    "max_lots": 5,              # hard cap on lots per trade (fixed or risk-sized)
    "max_premium_outlay_rs": 0.0,  # 0 = off; else cap premium x lot size x lots to this amount
    "max_trades_per_day": 3,
    "max_daily_loss": 3000.0,   # rupees; bot stops new entries after this
    "trade_start": "09:30",
    "no_new_entry_after": "14:45",
    "square_off_time": "15:15",
    "poll_seconds": 20,
    # SEBI: market orders are NOT allowed for retail algo trading -> always LIMIT at LTP +/- buffer
    "limit_buffer_pct": 2.0,    # buy at LTP+2%, sell at LTP-2%; exit retries widen to 4% then 8%
    "paper_delta": 0.5,         # paper P&L estimate = underlying move * delta
    "intrabar_stop": True,      # also check the stop against the live underlying price, not only closed candles
    "stop_confirm_ticks": 2,    # distinct fresh price observations beyond the stop before exiting (bad-tick filter)
    "max_signal_age_sec": 90,   # ignore a signal whose candle closed longer ago than this (stale data / restart)
    "reconcile_every_sec": 60,  # LIVE: compare bot vs broker positions this often (read-only)
}


def _q(v: str) -> str:
    """Quote values that dotenv could mis-read (spaces, #, quotes)."""
    return f"'{v}'" if any(ch in v for ch in " #\"'") and "'" not in v else v


def save_env(values: dict) -> None:
    """Update/append KEY=value lines in .env, keeping every other line as-is."""
    lines = []
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, encoding="utf-8") as f:
            lines = f.read().splitlines()
    done = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in values and not line.lstrip().startswith("#"):
            lines[i] = f"{key}={_q(values[key])}"
            done.add(key)
    lines += [f"{k}={_q(v)}" for k, v in values.items() if k not in done]
    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    if os.name == "posix":  # owner-only read/write (Windows: protect the folder instead)
        try:
            os.chmod(ENV_PATH, 0o600)
        except OSError:
            pass
    for k, v in values.items():
        os.environ[k] = v

APP_VERSION = "2026.12.04-2"
