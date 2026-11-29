"""Re-engagement template fallback (2026-11-29, WhatsApp 131047).

Proven in prod: free-form outside the 24 h customer-service window is
ACCEPTED by Meta (200 + wamid) then failed async with code 131047
"Re-engagement message" — Vincent received nothing after his window closed
(2026-11-29 05:10 UTC). The send endpoint now switches the default operator
lane to an approved UTILITY template when the last operator inbound is
older than 24 h; callers may also force a template per message.

No network, no DB: the service httpx client is faked, the route's window
probe is stubbed, and get_db is overridden like the other webhook tests.
"""

from types import SimpleNamespace

from fastapi.testclient import TestClient

import app.api.whatsapp as wa
import app.services.whatsapp_service as wss
from app.core.config import settings
from app.db.session import get_db
from app.main import app

RECIPIENT = "41797481975"
AUTH = {"Authorization": f"Bearer {settings.NEEDLE_TOKEN or settings.API_SECRET_KEY}"}


def _client() -> TestClient:
    app.dependency_overrides[get_db] = lambda: object()
    return TestClient(app)


def _route_service(calls: dict):
    async def send_text_message(recipient, text):
        calls["free_form"] = (recipient, text)
        return True, "wamid.FREE", {}

    async def send_template_message(recipient, template_name, language="en",
                                    body_params=None):
        calls["template"] = (recipient, template_name, language)
        return True, "wamid.TPL", {}

    return SimpleNamespace(send_text_message=send_text_message,
                           send_template_message=send_template_message)


def _post(client, body):
    return client.post("/api/whatsapp/send", json=body, headers=AUTH)


# ---------------------------------------------------------------- service ---

def test_service_builds_template_payload(monkeypatch):
    captured = {}

    class FakeResp:
        status_code = 200
        text = "{}"
        headers = {"content-type": "application/json"}

        def json(self):
            return {"messages": [{"id": "wamid.TPL1"}]}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["json"] = json
            return FakeResp()

    monkeypatch.setattr(wss.httpx, "AsyncClient", FakeClient)
    svc = wss.WhatsAppService(access_token="t", phone_number_id="pid")

    import asyncio
    ok, wamid, _ = asyncio.run(
        svc.send_template_message(RECIPIENT, "reengage_automation_notice"))
    assert ok is True
    assert wamid == "wamid.TPL1"
    assert captured["json"]["type"] == "template"
    assert captured["json"]["template"]["name"] == "reengage_automation_notice"
    assert captured["json"]["template"]["language"] == {"code": "en"}
    assert "components" not in captured["json"]["template"]  # no params


# ------------------------------------------------------------------ route ---

def test_stale_window_sends_template(monkeypatch):
    calls = {}
    monkeypatch.setattr(wa, "whatsapp_service", _route_service(calls))

    async def stale(db, recipient):
        return True

    monkeypatch.setattr(wa, "_operator_window_stale", stale)
    res = _post(_client(), {"session": "t", "text": "hello"})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["mode"] == f"template:{wa.REENGAGE_TEMPLATE}"
    assert calls["template"][1] == wa.REENGAGE_TEMPLATE
    assert "free_form" not in calls


def test_fresh_window_keeps_free_form(monkeypatch):
    calls = {}
    monkeypatch.setattr(wa, "whatsapp_service", _route_service(calls))

    async def fresh(db, recipient):
        return False

    monkeypatch.setattr(wa, "_operator_window_stale", fresh)
    res = _post(_client(), {"session": "t", "text": "hello"})
    assert res.status_code == 200
    assert res.json()["mode"] == "free-form"
    assert calls["free_form"] == (wa._needle_operator_senders() and res.json()["to"],
                                  "hello")
    assert "template" not in calls


def test_explicit_template_overrides_window_probe(monkeypatch):
    calls = {}
    monkeypatch.setattr(wa, "whatsapp_service", _route_service(calls))

    async def must_not_run(db, recipient):  # pragma: no cover
        raise AssertionError("window probe must be skipped when template given")

    monkeypatch.setattr(wa, "_operator_window_stale", must_not_run)
    res = _post(_client(), {"session": "t", "text": "hi", "template": "custom_x"})
    assert res.status_code == 200
    assert res.json()["mode"] == "template:custom_x"
    assert calls["template"][1] == "custom_x"


def test_window_probe_none_inbound_is_stale():
    class Result:
        @staticmethod
        def scalar_one_or_none():
            return None

    class StubDB:
        @staticmethod
        async def execute(_q):
            return Result()

    import asyncio
    with_setting = settings.NEEDLE_OPERATOR_SENDERS or "+41797481975"
    assert with_setting  # operators configured (default trusted number)
    stale = asyncio.run(wa._operator_window_stale(StubDB(), RECIPIENT))
    assert stale is True


def test_window_probe_recent_inbound_is_fresh():
    from datetime import UTC, datetime, timedelta

    class Result:
        @staticmethod
        def scalar_one_or_none():
            return datetime.now(UTC) - timedelta(hours=1)

    class StubDB:
        @staticmethod
        async def execute(_q):
            return Result()

    import asyncio
    assert asyncio.run(wa._operator_window_stale(StubDB(), RECIPIENT)) is False


def test_auto_template_failure_degrades_to_free_form(monkeypatch):
    """Template missing/unapproved must not 502 lanes (deploy-before-template safe)."""
    from types import SimpleNamespace
    calls = {}

    async def send_text_message(recipient, text):
        calls["free_form"] = text
        return True, "wamid.FREE2", {}

    async def send_template_message(recipient, template_name, language="en",
                                    body_params=None):
        calls["template"] = template_name
        return False, None, {"error": {"message": "(#131026) No message templates"}}

    monkeypatch.setattr(wa, "whatsapp_service",
                        SimpleNamespace(send_text_message=send_text_message,
                                        send_template_message=send_template_message))

    async def stale(db, recipient):
        return True

    monkeypatch.setattr(wa, "_operator_window_stale", stale)
    res = _post(_client(), {"session": "t", "text": "hello"})
    assert res.status_code == 200
    assert res.json()["ok"] is True
    assert res.json()["mode"] == "free-form"  # degraded, not template
    assert calls["template"] == wa.REENGAGE_TEMPLATE
    assert calls["free_form"] == "hello"


def test_explicit_template_failure_stays_strict(monkeypatch):
    from types import SimpleNamespace
    calls = {}

    async def send_text_message(recipient, text):  # pragma: no cover
        raise AssertionError("explicit template must NOT degrade to free-form")

    async def send_template_message(recipient, template_name, language="en",
                                    body_params=None):
        calls["template"] = template_name
        return False, None, {"error": {"message": "boom"}}

    monkeypatch.setattr(wa, "whatsapp_service",
                        SimpleNamespace(send_text_message=send_text_message,
                                        send_template_message=send_template_message))
    res = _post(_client(), {"session": "t", "text": "hi", "template": "custom_x"})
    assert res.status_code == 502
    assert calls["template"] == "custom_x"
