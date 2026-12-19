import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as module


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(module, "DASHBOARD_USER", "tester")
    monkeypatch.setattr(module, "DASHBOARD_PASSWORD", "test-password-very-long")
    monkeypatch.setattr(module, "WEBHOOK_SIGNING_KEY", "webhook-test-secret")
    monkeypatch.setattr(module, "DAILY_SEND_LIMIT", 50)
    monkeypatch.setattr(module, "MIN_SEND_INTERVAL_SECONDS", 0)
    module.init_db()
    with TestClient(module.app) as test_client:
        test_client.headers.update({"Authorization": "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtdmVyeS1sb25n"})
        yield test_client


def sign(raw: bytes, secret="webhook-test-secret"):
    timestamp = str(int(time.time()))
    signature = hmac.new(secret.encode(), raw + timestamp.encode(), hashlib.sha256).hexdigest()
    return {"X-Timestamp": timestamp, "X-Signature": signature}


def add_test_contact(client, consent=True):
    return client.post("/api/contacts", json={
        "name": "Test Contact", "phone": "9876543210", "consent": consent,
        "consent_source": "Test fixture opt-in"
    })


def test_health_is_public(client):
    assert client.get("/health").json()["status"] == "ok"


def test_contact_requires_consent(client):
    response = add_test_contact(client, consent=False)
    assert response.status_code == 400


def test_contact_normalization_and_revocation(client):
    response = add_test_contact(client)
    assert response.status_code == 200
    contact = response.json()
    assert contact["phone"] == "+919876543210"
    revoked = client.post(f"/api/contacts/{contact['id']}/revoke", json={})
    assert revoked.status_code == 200
    assert client.get("/api/contacts").json()[0]["consent"] == 0


def test_send_is_blocked_without_consent(client, monkeypatch):
    response = add_test_contact(client, consent=True)
    contact = response.json()
    client.post(f"/api/contacts/{contact['id']}/revoke", json={})
    monkeypatch.setattr(module, "gateway_request", lambda *a, **k: pytest.fail("gateway must not be called"))
    result = client.post("/api/send", json={"contact_id": contact["id"], "message": "hello", "confirm": True})
    assert result.status_code == 403


def test_send_posts_documented_smsgate_payload(client, monkeypatch):
    contact = add_test_contact(client).json()
    captured = {}
    fake = SimpleNamespace(status_code=202, text='', json=lambda: {"id": "msg-abc", "state": "Pending"})
    def fake_gateway(method, path, **kwargs):
        captured.update(method=method, path=path, **kwargs)
        return fake
    monkeypatch.setattr(module, "gateway_request", fake_gateway)
    result = client.post("/api/send", json={"contact_id": contact["id"], "message": "Test SMS", "confirm": True})
    assert result.status_code == 200
    assert captured["method"] == "POST" and captured["path"] == "messages"
    assert captured["json"] == {"textMessage": {"text": "Test SMS"}, "phoneNumbers": ["+919876543210"], "withDeliveryReport": True}
    assert result.json()["provider_message_id"] == "msg-abc"


def test_signed_incoming_webhook_is_saved_idempotently(client):
    envelope = {"id": "event-1", "event": "sms:received", "payload": {
        "messageId": "inbound-1", "message": "Hi dashboard", "sender": "+919111111111",
        "recipient": "+919222222222", "receivedAt": "2026-12-10T06:00:00Z"
    }}
    raw = json.dumps(envelope, separators=(",", ":")).encode()
    headers = sign(raw)
    one = client.post("/webhook", content=raw, headers=headers)
    two = client.post("/webhook", content=raw, headers=headers)
    assert one.status_code == 200 and two.status_code == 200
    rows = client.get("/api/messages").json()
    assert len(rows) == 1
    assert rows[0]["message"] == "Hi dashboard"
    assert rows[0]["direction"] == "incoming"


def test_webhook_rejects_invalid_signature(client):
    raw = b'{"event":"sms:received","payload":{"sender":"+919111111111","message":"no"}}'
    response = client.post("/webhook", content=raw, headers={"X-Timestamp": str(int(time.time())), "X-Signature": "bad"})
    assert response.status_code == 401


def test_operator_aliases():
    assert module.canonical_carrier("Vodafone Idea") == "Vi"
    assert module.canonical_carrier("Reliance Jio") == "Jio"
    assert module.canonical_carrier("Bharti Airtel") == "Airtel"


def test_dashboard_page_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "SMSGate Operations Dashboard" in response.text


def test_renew_consent_reactivates_contact(client):
    contact = add_test_contact(client).json()
    client.post(f"/api/contacts/{contact['id']}/revoke", json={})
    response = client.post(f"/api/contacts/{contact['id']}/consent", json={"consent": True, "consent_source": "New opt-in"})
    assert response.status_code == 200
    row = client.get("/api/contacts").json()[0]
    assert row["consent"] == 1
    assert row["consent_source"] == "New opt-in"
