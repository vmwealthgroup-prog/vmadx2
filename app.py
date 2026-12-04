"""VM ADX2 - Kotak Neo ADX auto-trading dashboard.  Run:  python app.py"""
import hmac
import logging
import os
import secrets
import sys
from urllib.parse import urlparse

import uvicorn
from fastapi import Body, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

import config
from engine.redact import RedactFilter
from engine.trader import Trader

os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.FileHandler("logs/bot.log", encoding="utf-8"), logging.StreamHandler()],
)

# Never write the MPIN / TOTP secret / consumer key / session tokens to bot.log or the console.
for _handler in logging.getLogger().handlers:
    _handler.addFilter(RedactFilter(lambda: [config.KOTAK.get(k, "") for k in ("mpin", "totp_secret", "consumer_key")]))

app = FastAPI(title="VM ADX2")
trader = Trader()
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# Per-process secret. The dashboard page embeds it and sends it on every state-changing request, so
# another website or local program cannot place/stop/square-off by POSTing to localhost.
API_TOKEN = os.environ.get("VMADX_API_TOKEN") or secrets.token_urlsafe(32)
_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def _hostname(value: str) -> str:
    value = (value or "").strip().lower()
    if value.startswith("["):
        return value[1:value.find("]")] if "]" in value else value
    return value.split(":")[0]


def _deny(message: str):
    return JSONResponse({"ok": False, "message": message}, status_code=403)


@app.middleware("http")
async def request_guard(request: Request, call_next):
    # 1) Host header must be one we serve (defeats DNS rebinding).
    if _hostname(request.headers.get("host", "")) not in config.ALLOWED_HOSTS:
        return _deny("Host not allowed")
    if request.method not in _SAFE_METHODS:
        # 2) Cross-site requests are refused outright.
        origin = request.headers.get("origin")
        if origin and origin != "null" and (urlparse(origin).hostname or "").lower() not in config.ALLOWED_HOSTS:
            return _deny("Cross-origin request blocked")
        if request.headers.get("sec-fetch-site") == "cross-site" or origin == "null":
            return _deny("Cross-site request blocked")
        # 3) Per-process token (CSRF).
        if not hmac.compare_digest(request.headers.get("x-vmadx-token", ""), API_TOKEN):
            return _deny("Missing or invalid API token - reload the dashboard page")
    return await call_next(request)


@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:
        html = f.read()
    html = html.replace("<head>", f'<head><meta name="vmadx-token" content="{API_TOKEN}">', 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/api/status")
def status():
    trader.update_spot()
    return trader.status()


@app.get("/api/chart")
def chart():
    return trader.chart


@app.post("/api/refresh")
def refresh():
    try:
        trader.refresh_data()
        return {"ok": True, "message": "Data refreshed"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": str(e)}


@app.post("/api/start")
def start():
    return trader.start()


@app.post("/api/stop")
def stop():
    trader.stop()
    return {"ok": True, "message": "Bot stopped"}


@app.post("/api/settings")
def settings(body: dict = Body(...)):
    try:
        trader.update_settings(body)
        return {"ok": True, "message": "Settings saved"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": f"Invalid setting: {e}"}


@app.post("/api/login")
def login(body: dict = Body(default={})):
    result = trader.kotak.login(str(body.get("totp", "")).strip())
    if result.get("ok"):
        rec = trader.after_login()
        result = {**result, "reconcile": rec, "message": f"{result.get('message', '')} | Reconcile: {rec['status']} {rec['detail']}".strip()}
    return result


@app.post("/api/logout")
def logout(request: Request):
    client = request.client.host if request.client else "unknown"
    logging.warning(
        "MODE_DIAG endpoint=/api/logout client=%s live_before=%s referer=%s user_agent=%s",
        client, trader.live, request.headers.get("referer", "-"),
        request.headers.get("user-agent", "-"),
    )
    if trader.live:
        trader.set_live(False)
    trader.kotak.logout()
    return {"ok": True, "message": "Logged out"}


@app.post("/api/live")
def live(request: Request, body: dict = Body(...)):
    client = request.client.host if request.client else "unknown"
    enable = bool(body.get("enable"))
    logging.warning(
        "MODE_DIAG endpoint=/api/live client=%s requested_enable=%s live_before=%s referer=%s user_agent=%s",
        client, enable, trader.live,
        request.headers.get("referer", "-"),
        request.headers.get("user-agent", "-"),
    )
    if enable and body.get("confirm") != "LIVE":
        return {"ok": False, "message": "Type LIVE to confirm"}
    return trader.set_live(enable)


@app.post("/api/reconcile")
def reconcile():
    return {"ok": True, **trader.reconcile("manual")}


@app.post("/api/ack_halt")
def ack_halt(body: dict = Body(default={})):
    """Operator confirms broker state was checked. Body: {"confirm": "ACK", "clear_position": false}."""
    if body.get("confirm") != "ACK":
        return {"ok": False, "message": "Type ACK to confirm you verified positions in the Kotak app"}
    return trader.ack_halt(clear_position=bool(body.get("clear_position")))


@app.post("/api/squareoff")
def squareoff():
    return trader.exit_position("Manual square-off")


CRED_KEYS = {"consumer_key": "KOTAK_CONSUMER_KEY", "mobile_number": "KOTAK_MOBILE_NUMBER",
             "ucc": "KOTAK_UCC", "mpin": "KOTAK_MPIN"}


def _mask(v: str, keep: int = 4) -> str:
    return "" if not v else ("*" * max(len(v) - keep, 0)) + v[-keep:]


@app.get("/api/credentials")
def get_credentials():
    k = config.KOTAK
    return {"consumer_key": _mask(k["consumer_key"]), "mobile_number": "" if "X" in k["mobile_number"] else k["mobile_number"],
            "ucc": k["ucc"], "mpin_set": bool(k["mpin"]), "consumer_key_set": bool(k["consumer_key"])}


@app.post("/api/credentials")
def save_credentials(body: dict = Body(...)):
    new = {}
    for field, env_key in CRED_KEYS.items():
        v = str(body.get(field, "")).strip()
        if not v or "*" in v:  # blank or masked value = keep existing
            continue
        if any(ch in v for ch in "\r\n"):
            return {"ok": False, "message": f"Invalid {field}"}
        if field == "mobile_number" and not v.startswith("+"):
            v = "+91" + v.lstrip("0")
        if field == "mpin" and not (v.isdigit() and len(v) in (4, 6)):
            return {"ok": False, "message": "MPIN must be 4 or 6 digits"}
        new[env_key] = v
        config.KOTAK[field] = v
    if not new:
        return {"ok": False, "message": "Nothing new to save (fields unchanged)"}
    try:
        config.save_env(new)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": f"Could not write .env: {e}"}
    trader.kotak.cfg = config.KOTAK
    saved = ", ".join(k.replace("KOTAK_", "") for k in new)
    return {"ok": True, "message": f"Saved to .env: {saved}. Click 'Test Kotak data', then TOTP + Login"}


@app.post("/api/test_kotak")
def test_kotak():
    und = config.UNDERLYINGS[trader.settings["underlying"]]
    try:
        spot = trader.kotak.index_ltp(und["kotak"])
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": f"Kotak live quote failed (check consumer key): {e}"}
    try:
        df = trader.kotak.candles(und, trader.settings["timeframe"])
        if df.empty:
            raise RuntimeError("Kotak returned an empty candle set")
        c = f"{len(df)} candles, last {str(df.index[-1])[:16]}"
        trader.data_source, trader.data_note = "KOTAK", ""
        candles_ok = True
    except Exception as e:  # noqa: BLE001
        c = f"candles failed: {str(e)[:200]}"
        trader.data_source = "KOTAK ERROR"
        trader.data_note = c
        candles_ok = False
    return {
        "ok": candles_ok,
        "spot_ok": True,
        "candles_ok": candles_ok,
        "message": f"Kotak live quote OK: {und['kotak']} LTP {spot:,.2f} | {c}",
    }


@app.get("/api/kotak/positions")
def kotak_positions():
    try:
        return {"ok": True, "data": trader.kotak.positions()}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": str(e), "data": []}


@app.get("/api/kotak/orders")
def kotak_orders():
    try:
        return {"ok": True, "data": trader.kotak.orders()}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": str(e), "data": []}


if __name__ == "__main__":
    if config.HOST not in config.LOOPBACK_HOSTS and os.environ.get("ALLOW_NON_LOOPBACK", "").lower() != "true":
        sys.exit(f"Refusing to bind the trading dashboard to {config.HOST}: it controls a brokerage account. "
                 "Use HOST=127.0.0.1, or set ALLOW_NON_LOOPBACK=true and put your own authenticated proxy in front.")
    print(f"\n  VM ADX2 dashboard -> http://{config.HOST}:{config.PORT}\n")
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="warning")
