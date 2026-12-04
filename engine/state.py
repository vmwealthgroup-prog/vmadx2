"""Durable bot state (atomic JSON write).

A restart must never reset the daily trade/loss counters or forget an open
position. State lives in logs/state.json (git-ignored). Writes are atomic
(temp file + fsync + os.replace) so a crash cannot leave a half-written file.
"""
import datetime as dt
import json
import logging
import os
import tempfile

log = logging.getLogger("state")

STATE_FILE = os.path.join("logs", "state.json")
SCHEMA = 1


def save(data: dict) -> None:
    payload = {
        "schema": SCHEMA,
        "saved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        **data,
    }
    directory = os.path.dirname(STATE_FILE) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load():
    """Return the saved dict, None if no state exists, or {"_corrupt": True}.

    An unreadable file is quarantined (renamed) instead of being silently
    ignored, so the caller can fail closed.
    """
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.error("State file unreadable: %s", exc)
        _quarantine()
        return {"_corrupt": True}
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        log.error("State file has an unknown format")
        _quarantine()
        return {"_corrupt": True}
    return data


def _quarantine() -> None:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    target = f"{STATE_FILE}.corrupt-{stamp}"
    try:
        os.replace(STATE_FILE, target)
        log.error("Corrupt state file moved to %s", target)
    except OSError:
        pass
