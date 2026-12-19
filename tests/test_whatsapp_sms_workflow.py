from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
import app as module


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "DB_PATH", tmp_path / "test-wa-workflow.db")
    monkeypatch.setattr(module, "DASHBOARD_USER", "tester")
    monkeypatch.setattr(module, "DASHBOARD_PASSWORD", "test-password-very-long")
    module.init_db()
    with TestClient(module.app) as test_client:
        test_client.headers.update({"Authorization": "Basic dGVzdGVyOnRlc3QtcGFzc3dvcmQtdmVyeS1sb25n"})
        yield test_client


def add_whatsapp_number_message(module, from_wa="919111111111@c.us", number="9876543210"):
    module.ensure_sms_workflow_schema()
    with module.db() as con:
        cur = con.execute(
            """INSERT INTO whatsapp_inbound
               (from_wa,raw_text,parsed_phone,valid,reason,contact_id,received_at)
               VALUES(?,?,?,?,?,?,?)""",
            (from_wa, number, "+91" + number, 1, None, None, module.utc_now()),
        )
        return cur.lastrowid


def test_whatsapp_number_appears_in_unified_sms_intake_candidates(client):
    wa_id = add_whatsapp_number_message(module)

    candidates = client.get("/api/sms-intake/candidates").json()
    row = next(item for item in candidates if item.get("whatsapp_inbound_id") == wa_id)

    assert row["source_channel"] == "whatsapp"
    assert row["sender"] == "919111111111@c.us"
    assert row["candidate_numbers"] == ["+919876543210"]

    created = client.post("/api/sms-intake", json={
        "whatsapp_inbound_id": wa_id,
        "target_mobile": "+919876543210",
    })
    assert created.status_code == 200, created.text
    intake = created.json()
    assert intake["source_channel"] == "whatsapp"
    assert intake["whatsapp_inbound_id"] == wa_id
    assert intake["source_message_id"] is None
    assert intake["status"] == "Pending review"

    duplicate = client.post("/api/sms-intake", json={
        "whatsapp_inbound_id": wa_id,
        "target_mobile": "+919876543210",
    })
    assert duplicate.status_code == 409


def test_whatsapp_intake_can_create_a_linked_case_draft(client):
    wa_id = add_whatsapp_number_message(module)
    intake = client.post("/api/sms-intake", json={
        "whatsapp_inbound_id": wa_id,
        "target_mobile": "+919876543210",
    }).json()
    with module.db() as con:
        con.execute(
            "UPDATE sms_intake SET status='Approved',operator='Jio' WHERE id=?",
            (intake["id"],),
        )

    response = client.post(f"/api/sms-intake/{intake['id']}/create-case", json={
        "operator": "Jio",
        "case_reference": "WA-CASE-001",
        "authorization_reference": "AUTH-TEST-001",
        "requester_name": "Test Reviewer",
        "purpose": "Test that WhatsApp intake case linkage is preserved.",
        "confirm_authorized": True,
    })
    assert response.status_code == 200, response.text
    case = response.json()
    assert case["whatsapp_inbound_id"] == wa_id
    assert case["sms_intake_id"] == intake["id"]


def test_whatsapp_mock_operator_reply_returns_to_original_whatsapp_sender(client, monkeypatch):
    wa_id = add_whatsapp_number_message(module)
    intake_response = client.post("/api/sms-intake", json={
        "whatsapp_inbound_id": wa_id,
        "target_mobile": "+919876543210",
    })
    assert intake_response.status_code == 200, intake_response.text
    intake_id = intake_response.json()["id"]

    with module.db() as con:
        con.execute("UPDATE sms_intake SET operator='Jio' WHERE id=?", (intake_id,))

    sent = {}
    def fake_post(url, **kwargs):
        sent.update(url=url, **kwargs)
        return SimpleNamespace(status_code=200, text="", json=lambda: {"status": "sent"})

    monkeypatch.setattr(module, "wa_sidecar", lambda: "http://127.0.0.1:8791")
    monkeypatch.setattr(
        module, "get_setting",
        lambda key, default=None: "whatsapp-test-token" if key == "whatsapp_webhook_token" else default,
    )
    monkeypatch.setattr(module.requests, "post", fake_post)
    monkeypatch.setattr(
        module, "gateway_request",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("SMS gateway must not be used for WhatsApp intake")),
    )

    result = client.post(f"/api/sms-intake/{intake_id}/simulate-exchange", json={})
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload["mock_reply_delivery"]["channel"] == "whatsapp"
    assert payload["mock_reply_delivery"]["status"] == "accepted"
    assert payload["mock_reply_whatsapp_delivery"]["status"] == "accepted"
    assert sent["url"] == "http://127.0.0.1:8791/send"
    assert sent["headers"]["X-Token"] == "whatsapp-test-token"
    assert sent["json"]["to"] == "919111111111@c.us"
    assert "+919876543210" not in sent["json"]["to"]
    assert sent["json"]["text"].startswith("SIMULATION ONLY — NOT AN OPERATOR RESPONSE")
    assert "Lat 0.00000" in sent["json"]["text"]
    assert "NO_REAL_LOCATION" in sent["json"]["text"]

    with module.db() as con:
        simulation = con.execute(
            "SELECT * FROM sms_intake_operator_simulations WHERE sms_intake_id=? ORDER BY id DESC LIMIT 1",
            (intake_id,),
        ).fetchone()
    assert simulation["mock_reply_whatsapp_state"] == "sent"
    assert simulation["mock_reply_whatsapp_to_masked"].endswith("1111")
