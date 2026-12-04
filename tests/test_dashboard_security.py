import logging
import os
import subprocess
import sys
import re

import pytest
from fastapi.testclient import TestClient

import app as app_module
import config
from engine.redact import RedactFilter, redact_text

TOKEN = app_module.API_TOKEN


@pytest.fixture
def client():
    return TestClient(app_module.app, base_url="http://127.0.0.1:8000")


def post(client, path, token=TOKEN, **headers):
    h = dict(headers)
    if token is not None:
        h["X-VMADX-Token"] = token
    return client.post(path, json={}, headers=h)


# ---------------- host / token / origin ----------------
def test_page_embeds_the_token_and_is_not_cached(client):
    r = client.get("/")
    assert r.status_code == 200
    assert f'name="vmadx-token" content="{TOKEN}"' in r.text
    assert r.headers["cache-control"] == "no-store"


def test_post_without_token_is_rejected(client):
    r = post(client, "/api/stop", token=None)
    assert r.status_code == 403 and "token" in r.json()["message"].lower()


def test_post_with_wrong_token_is_rejected(client):
    assert post(client, "/api/stop", token="nope").status_code == 403


def test_post_with_token_and_same_origin_is_accepted(client):
    assert post(client, "/api/stop", Origin="http://127.0.0.1:8000").status_code == 200
    assert post(client, "/api/stop", Origin="http://localhost:8000").status_code == 200


def test_cross_origin_post_blocked_even_with_valid_token(client):
    assert post(client, "/api/stop", Origin="http://evil.example").status_code == 403
    assert post(client, "/api/stop", Origin="null").status_code == 403
    assert post(client, "/api/stop", **{"Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_dns_rebinding_host_is_rejected_for_reads_and_writes():
    evil = TestClient(app_module.app, base_url="http://attacker.example:8000")
    assert evil.get("/api/status").status_code == 403
    assert evil.post("/api/stop", json={}, headers={"X-VMADX-Token": TOKEN}).status_code == 403


def test_get_endpoints_work_without_a_token(client):
    assert client.get("/api/status").status_code == 200


def test_ack_halt_requires_explicit_confirmation(client):
    r = client.post("/api/ack_halt", json={}, headers={"X-VMADX-Token": TOKEN})
    assert r.json()["ok"] is False
    r = client.post("/api/ack_halt", json={"confirm": "ACK"}, headers={"X-VMADX-Token": TOKEN})
    assert r.json()["ok"] is True


def test_dashboard_page_sends_token_and_has_halt_banner():
    html = open(os.path.join("static", "index.html"), encoding="utf-8").read()
    assert "X-VMADX-Token" in html and 'id="halt"' in html and "ackHalt" in html


def test_non_loopback_bind_is_refused():
    env = {**os.environ, "HOST": "0.0.0.0"}
    env.pop("ALLOW_NON_LOOPBACK", None)
    out = subprocess.run([sys.executable, "app.py"], env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode != 0 and "Refusing to bind" in (out.stderr + out.stdout)


# ---------------- log redaction ----------------
def test_redacts_secret_values_and_key_value_pairs():
    text = redact_text('login ok mpin=123456 "totp_secret": "JBSWY3DPEHPK3PXP" Authorization: Bearer abc.def-ghi',
                       secrets=["JBSWY3DPEHPK3PXP"])
    assert "123456" not in text and "JBSWY3DPEHPK3PXP" not in text and "abc.def-ghi" not in text
    assert "login ok" in text


def test_redact_filter_masks_log_records(caplog):
    handler = logging.StreamHandler()
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "key %s used, consumer_key=%s", ("SECRETVALUE1", "CK-999999"), None)
    f = RedactFilter(lambda: ["SECRETVALUE1"])
    assert f.filter(record) is True
    msg = record.getMessage()
    assert "SECRETVALUE1" not in msg and "CK-999999" not in msg


def test_redaction_does_not_hide_ordinary_order_logs():
    line = "place_order NIFTY25DEC25000CE qty=65 token=9 price=101.5 status=complete"
    assert redact_text(line) == line


# ---------------- secrets storage ----------------
def test_secret_prefers_env_then_keyring(monkeypatch):
    import types
    fake = types.SimpleNamespace(get_password=lambda svc, key: "from-keyring")
    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.delenv("KOTAK_MPIN_TEST", raising=False)
    assert config.secret("KOTAK_MPIN_TEST") == "from-keyring"
    monkeypatch.setenv("KOTAK_MPIN_TEST", "654321")
    assert config.secret("KOTAK_MPIN_TEST") == "654321"


def test_secret_without_keyring_is_blank(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)      # import fails
    monkeypatch.delenv("KOTAK_NOPE", raising=False)
    assert config.secret("KOTAK_NOPE") == ""


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
def test_env_file_is_owner_only(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    monkeypatch.setattr(config, "ENV_PATH", str(path))
    config.save_env({"KOTAK_MPIN": "123456"})
    assert (path.stat().st_mode & 0o777) == 0o600
