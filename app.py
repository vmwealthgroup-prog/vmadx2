"""VM ADX2 - Kotak Neo ADX auto-trading dashboard.  Run:  python app.py"""
import logging
import os

import uvicorn
from fastapi import Body, FastAPI, Request
from fastapi.responses import FileResponse

import config
from engine.trader import Trader

os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.FileHandler("logs/bot.log", encoding="utf-8"), logging.StreamHandler()],
)

app = FastAPI(title="VM ADX2")
trader = Trader()
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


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
    print(f"\n  VM ADX2 dashboard -> http://{config.HOST}:{config.PORT}\n")
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="warning")
