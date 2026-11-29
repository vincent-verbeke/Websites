"""Unit & API tests for public website contact-form email dispatch and lead notifications."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient

from app.api.v1 import contact_email as ce
from app.api.v1 import endpoints as ep
from app.core.config import settings
from app.main import app
from app.schemas.dto import LeadResponse

client = TestClient(app)


def _headers(token: str | None = None) -> dict[str, str]:
    return {"X-Form-Token": token if token is not None else settings.CONTACT_FORM_TOKEN}


def test_contact_email_rejects_missing_or_wrong_token(monkeypatch):
    ce.reset_rate_limits()
    payload = {
        "to": ["vincent.verbeke@kuroliv.ch"],
        "subject": "Hello",
        "body_text": "Name: Jane\nEmail: jane@example.com\n\nMessage:\nHi",
    }
    r_missing = client.post("/api/v1/public/contact-email", json=payload)
    assert r_missing.status_code == 401

    r_wrong = client.post(
        "/api/v1/public/contact-email",
        headers=_headers("wrong-token"),
        json=payload,
    )
    assert r_wrong.status_code == 401


def test_contact_email_blocks_non_allowlisted_recipient_no_open_relay(monkeypatch):
    ce.reset_rate_limits()
    called = False

    async def fake_send(**_kw):
        nonlocal called
        called = True
        return True

    monkeypatch.setattr(ce.m365_service, "send_email", fake_send)

    r = client.post(
        "/api/v1/public/contact-email",
        headers=_headers(),
        json={
            "to": ["victim@external-domain.org"],
            "subject": "Spam attempt",
            "body_text": "Should never be relayed",
        },
    )
    assert r.status_code == 403
    assert called is False


def test_contact_email_dispatches_and_extracts_reply_to_and_escapes_html(monkeypatch):
    ce.reset_rate_limits()
    captured: dict = {}

    async def fake_send(*, to_recipients, subject, body_html, reply_to=None):
        captured["to"] = to_recipients
        captured["subject"] = subject
        captured["body_html"] = body_html
        captured["reply_to"] = reply_to
        return True

    monkeypatch.setattr(ce.m365_service, "send_email", fake_send)

    r = client.post(
        "/api/v1/public/contact-email",
        headers=_headers(),
        json={
            "to": ["vincent.verbeke@kuroliv.ch", "liz.mallet@kuroliv.ch"],
            "subject": "Sailing Florentine\r\nHeaderInject",
            "body_text": "Name: <script>alert(1)</script>\nEmail: sailor@example.ch\n\nMessage:\nAhoy!",
            "website": "sailingflorentine.com",
        },
    )
    assert r.status_code == 200
    assert r.json() == {"status": "sent"}
    assert captured["to"] == ["vincent.verbeke@kuroliv.ch", "liz.mallet@kuroliv.ch"]
    assert "\n" not in captured["subject"] and "\r" not in captured["subject"]
    assert captured["reply_to"] == "sailor@example.ch"
    assert "<script>" not in captured["body_html"]
    assert "&lt;script&gt;" in captured["body_html"]
    assert "sailingflorentine.com" in captured["body_html"]


def test_legacy_mail_send_email_alias_and_bearer_auth(monkeypatch):
    ce.reset_rate_limits()

    async def fake_send(**_kw):
        return True

    monkeypatch.setattr(ce.m365_service, "send_email", fake_send)

    r = client.post(
        "/mail/send-email",
        headers={"Authorization": f"Bearer {settings.CONTACT_FORM_TOKEN}"},
        json={
            "to": ["info@angerik.ch", "info@angerik.be"],
            "subject": "Bier Anfrage",
            "body_text": "Name: Marc\nEmail: marc@example.be\n\nMessage:\nProst",
        },
    )
    assert r.status_code == 200
    assert r.json() == {"status": "sent"}


def test_honeypot_silently_drops_without_calling_graph(monkeypatch):
    ce.reset_rate_limits()
    called = False

    async def fake_send(**_kw):
        nonlocal called
        called = True
        return True

    monkeypatch.setattr(ce.m365_service, "send_email", fake_send)

    r = client.post(
        "/api/v1/public/contact-email",
        headers=_headers(),
        json={
            "to": ["vincent.verbeke@kuroliv.ch"],
            "subject": "Bot",
            "body_text": "Buy links",
            "honeypot": "http://spam.bot",
        },
    )
    assert r.status_code == 200
    assert called is False


def test_rate_limit_blocks_excess_submissions(monkeypatch):
    ce.reset_rate_limits()
    monkeypatch.setattr(settings, "CONTACT_FORM_RATE_LIMIT_MAX", 2)

    async def fake_send(**_kw):
        return True

    monkeypatch.setattr(ce.m365_service, "send_email", fake_send)

    body = {
        "to": ["vincent.verbeke@kuroliv.ch"],
        "subject": "Test",
        "body_text": "Hello",
    }
    assert client.post("/api/v1/public/contact-email", headers=_headers(), json=body).status_code == 200
    assert client.post("/api/v1/public/contact-email", headers=_headers(), json=body).status_code == 200
    r3 = client.post("/api/v1/public/contact-email", headers=_headers(), json=body)
    assert r3.status_code == 429
    ce.reset_rate_limits()


def test_cors_allows_portfolio_websites_and_x_form_token():
    for origin in (
        "https://www.kuroliv.ch",
        "https://www.2thecloud.ch",
        "https://www.sailingflorentine.com",
        "https://www.angerik.ch",
        "https://www.kubotics.ch",
    ):
        r = client.options(
            "/api/v1/public/contact-email",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type,X-Form-Token",
            },
        )
        assert r.status_code == 200, f"CORS failed for {origin}"
        assert r.headers.get("access-control-allow-origin") == origin


def test_submit_lead_sends_best_effort_notification_email(monkeypatch):
    notified: dict = {}

    async def fake_process_lead(payload, _db):
        return LeadResponse(
            contact_id=uuid.uuid4(),
            status="created",
            message="ok",
        )

    async def fake_send(*, to_recipients, subject, body_html, reply_to=None):
        notified["to"] = to_recipients
        notified["subject"] = subject
        notified["body_html"] = body_html
        notified["reply_to"] = reply_to
        return True

    async def fake_db():
        yield None

    app.dependency_overrides[ep.get_db] = fake_db
    try:
        monkeypatch.setattr(ep.lead_service, "process_inbound_lead", fake_process_lead)
        monkeypatch.setattr(ep.m365_service, "send_email", fake_send)

        r = client.post(
            "/api/v1/leads",
            json={
                "first_name": "Lukas",
                "last_name": "Huber",
                "email": "lukas@industrie.ch",
                "primary_interest": "Unitree H2",
                "project_description": "Interested in an H2 test day",
            },
        )
        assert r.status_code == 201
        assert notified["to"] == ["vincent.verbeke@kuroliv.ch"]
        assert notified["reply_to"] == "lukas@industrie.ch"
        assert "Lukas Huber" in notified["subject"]
        assert "Interested in an H2 test day" in notified["body_html"]
    finally:
        app.dependency_overrides.pop(ep.get_db, None)
