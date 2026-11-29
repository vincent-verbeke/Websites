"""Tests for the daily invoice watch (F2) + Bexio payment summary (F4).

No network: Graph/Bexio calls go through httpx.MockTransport (transport
records method+URL so dry-run can PROVE no upload happened) and the M365
seams are monkeypatched — same rationale as tests/test_mail_agent_recovery.py.
Run: .venv/bin/python -m pytest tests/test_invoice_watch.py -q
"""
from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services import invoice_payment_summary as ips
from app.services import invoice_watch as iw
from app.services.m365_service import m365_service

SINCE = datetime(2026, 11, 26, tzinfo=UTC)
MSG = {
    "id": "msg1",
    "subject": "Rechnung 2026-11 von Lieferant",
    "from": {"emailAddress": {"address": "supplier@example.com", "name": "Supplier"}},
    "receivedDateTime": "2026-11-27T10:00:00Z",
    "internetMessageId": "<msg1@example.com>",
}
ATTACHMENTS = [{"id": "att1", "name": "Rechnung RE123.pdf",
                "size": 1234, "isInline": False}]


@pytest.fixture(autouse=True)
def _graph_token(monkeypatch):
    """All Graph calls authenticate with this stub — never MSAL/certs."""
    monkeypatch.setattr(m365_service, "get_access_token", lambda: "test-token")


def _graph_transport(store_items: list[dict] | None = None,
                     upload_status: int = 201):
    """MockTransport for the F2 Graph endpoints; records (method, url)."""
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = str(request.url).split("?", 1)[0]
        requests.append((request.method, str(request.url)))
        if "mailFolders/inbox/messages" in path:
            return httpx.Response(200, json={"value": [MSG]})
        if path.endswith("/messages/msg1/attachments"):
            return httpx.Response(200, json={"value": ATTACHMENTS})
        if "attachments/att1" in path and ("$value" in path
                                           or "%24value" in path):
            return httpx.Response(200, content=b"%PDF-1.4 fake",
                                  headers={"content-type": "application/pdf"})
        if path.endswith("/children"):
            if "/drive/items/" in path:
                # No folder recursion needed in tests: everything lives at root.
                return httpx.Response(200, json={"value": []})
            files = [
                {"id": f"f{i}", "name": it["name"],
                 "file": {"mimeType": "application/pdf"}}
                for i, it in enumerate(store_items or [])
            ]
            return httpx.Response(200, json={"value": files})
        if request.method == "PUT" and "/drive/root:" in path:
            return httpx.Response(upload_status, json={"id": "item1"})
        return httpx.Response(404, json={"error": {"message": path}})

    return httpx.MockTransport(handler), requests


# ------------------------------------------------------------------ (a) pure ---
@pytest.mark.parametrize(
    ("name", "subject", "expected"),
    [
        ("Rechnung RE123.pdf", "", True),
        ("Invoice-BFSSNIZN-15169.pdf", "Your receipt from ElevenLabs", True),
        ("Receipt-2957.pdf", "", False),            # EXCLUDE receipt[-_ ]
        ("Lieferschein X.pdf", "", False),          # EXCLUDE lieferschein
        ("e-ticket_1.pdf", "", False),              # EXCLUDE ticket
        ("Rechnung.pdf", "Kündigung Vertrag", False),  # SUBJECT_EXCLUDE wins
        ("F2631594.pdf", "", True),                 # INCLUDE f\d{5,}
        ("notes.pdf", "Project update", False),     # no invoice keyword
        ("photo.png", "Rechnung", False),           # DOC_EXTS gate: no images
    ],
)
def test_is_invoice_candidate_matrix(name, subject, expected):
    assert iw.is_invoice_candidate(name, subject) is expected


def test_target_folder_for_quarters():
    assert iw.target_folder_for("2026-11-02") == "2026 Q4/11"
    assert iw.target_folder_for("2026-09-03") == "2026 Q3/09"
    assert iw.target_folder_for("2026-01-31") == "2026 Q1/01"
    # compact form accepted too (spec param name date_str_YYYYMMDD)
    assert iw.target_folder_for("20261102") == "2026 Q4/11"


def test_maybe_start_loop_default_off(monkeypatch):
    monkeypatch.setattr(settings, "INVOICE_WATCH_ENABLED", False)
    assert iw.maybe_start_invoice_loop() is None   # default-off contract


# --------------------------------------------------------- (c) dry-run run ---
@pytest.mark.asyncio
async def test_run_once_dry_run_reports_but_never_uploads():
    transport, requests = _graph_transport(store_items=[])
    client = httpx.AsyncClient(transport=transport)
    report = await iw.run_once(client=client, since=SINCE, dry_run=True)
    await client.aclose()

    assert report["dry_run"] is True
    assert report["errors"] == []
    assert report["filed"] == []
    assert len(report["would_file"]) == 1
    entry = report["would_file"][0]
    assert entry["name"] == "Rechnung RE123.pdf"
    assert entry["target_folder"] == "2026 Q4/11"   # email date 2026-11-27
    assert entry["sender"] == "supplier@example.com"
    # HARD guarantee: dry-run issues no download and no upload
    assert [m for m, _ in requests if m == "PUT"] == []
    assert not any("$value" in u or "%24value" in u for _, u in requests)


# ----------------------------------------------------------- (d) apply runs ---
@pytest.mark.asyncio
async def test_run_once_apply_uploads_then_dedupes():
    transport, requests = _graph_transport(store_items=[])
    client = httpx.AsyncClient(transport=transport)
    report = await iw.run_once(client=client, since=SINCE, dry_run=False)
    await client.aclose()

    assert report["dry_run"] is False
    assert report["errors"] == []
    assert report["would_file"] == []
    assert len(report["filed"]) == 1
    filed = report["filed"][0]
    assert filed["name"] == "Rechnung RE123.pdf"
    assert filed["target_folder"] == "2026 Q4/11"
    puts = [u for m, u in requests if m == "PUT"]
    assert len(puts) == 1
    assert "/drive/root:" in puts[0]
    assert iw.last_run is not None                   # date-only module var

    # second run: store index now CONTAINS the basename -> skipped, no PUT
    transport2, requests2 = _graph_transport(store_items=[{
        "name": "Rechnung RE123.pdf",
        "path": ("/Documents/KuroLIV GmbH/Boekhouding/Invoices Incoming/"
                 "2026 Q4/11/Rechnung RE123.pdf"),
    }])
    client2 = httpx.AsyncClient(transport=transport2)
    report2 = await iw.run_once(client=client2, since=SINCE, dry_run=False)
    await client2.aclose()

    assert report2["filed"] == []
    assert report2["skipped_existing"] == ["Rechnung RE123.pdf"]
    assert [m for m, _ in requests2 if m == "PUT"] == []   # idempotent


# ------------------------------------------------------- (e) payment summary ---
def _bexio_transport(bills: list[dict]):
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url)))
        host = request.url.host
        if host == "auth.bexio.com":
            return httpx.Response(200, json={"access_token": "bexio-token",
                                             "expires_in": 3600})
        if host == "api.bexio.com" and "/4.0/purchase/bills" in str(request.url):
            return httpx.Response(200, json={"data": bills,
                                             "paging": {"page": 1,
                                                        "page_count": 1}})
        return httpx.Response(404, json={})

    return httpx.MockTransport(handler), requests


def _spy_sent(monkeypatch) -> list[tuple[str, str, str]]:
    sent: list[tuple[str, str, str]] = []

    async def fake_send(recipient, subject, body_html):
        sent.append((recipient, subject, body_html))
        return True

    monkeypatch.setattr(m365_service, "send_confirmation_email", fake_send)
    return sent


@pytest.mark.asyncio
async def test_payment_summary_sends_once_when_bills_need_payment(monkeypatch):
    bills = [
        {"id": 1, "vendor_ref": "RE-2026-001", "supplier_id": 42,
         "pending_amount": "150.00", "overdue": True, "currency_code": "CHF"},
        {"id": 2, "vendor_ref": "RE-2026-002", "supplier_id": 43,
         "pending_amount": "0.00", "overdue": False, "currency_code": "CHF"},
    ]
    transport, _ = _bexio_transport(bills)
    sent = _spy_sent(monkeypatch)
    client = httpx.AsyncClient(transport=transport)

    result = await ips.run_once(client=client)
    await client.aclose()

    assert result["sent"] is True
    assert result["needs_payment"] == 1
    assert result["overdue"] == 1
    assert result["paid"] == 1
    assert len(sent) == 1
    recipient, subject, body_html = sent[0]
    assert recipient                              # organizer mailbox fallback
    assert subject == "[Invoices] 1 payment(s) due — daily summary"
    assert "1 invoice(s) need payment (1 overdue)" in body_html
    assert "already paid (incl. credit-card auto-paid)" in body_html
    assert "Source: Bexio purchase bills," in body_html
    assert "OVERDUE" in body_html


@pytest.mark.asyncio
async def test_payment_summary_sends_nothing_when_all_paid(monkeypatch):
    bills = [
        {"id": 1, "vendor_ref": "RE-2026-001", "supplier_id": 42,
         "pending_amount": "0.00", "currency_code": "CHF"},
        {"id": 2, "vendor_ref": "RE-2026-002", "supplier_id": 43,
         "pending_amount": None, "currency_code": "CHF"},  # missing = paid
    ]
    transport, requests = _bexio_transport(bills)
    sent = _spy_sent(monkeypatch)
    client = httpx.AsyncClient(transport=transport)

    result = await ips.run_once(client=client)
    await client.aclose()

    assert result == {"sent": False, "reason": "no open bills",
                      "needs_payment": 0, "paid": 2}
    assert sent == []                             # NOTHING emailed, hard rule
    assert any("/4.0/purchase/bills" in u for _, u in requests)  # did analyse


@pytest.mark.asyncio
async def test_payment_summary_bad_refresh_token_raises_clear_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_grant"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(RuntimeError, match="BEXIO_REFRESH_TOKEN invalid/rotated"):
        await ips.run_once(client=client)
    await client.aclose()


# ------------------------------------------------------------------- API ------
client = TestClient(app)   # NO context manager -> lifespan (loops/DDL) never runs
AUTH = {"Authorization": f"Bearer {settings.API_SECRET_KEY}"}


def test_status_requires_bearer_and_hides_secrets():
    assert client.get("/api/v1/invoices/status").status_code == 401
    r = client.get("/api/v1/invoices/status", headers=AUTH)
    assert r.status_code == 200
    d = r.json()
    assert d["enabled"] is settings.INVOICE_WATCH_ENABLED
    assert d["dry_run"] is settings.INVOICE_WATCH_DRY_RUN
    assert d["payment_summary_enabled"] is settings.INVOICE_PAYMENT_SUMMARY_ENABLED
    assert d["upn"] == iw.resolve_upn()
    assert "last_run" in d
    # NEVER expose secrets: no Bexio material, no API secret key
    blob = str(d)
    assert "BEXIO_CLIENT_SECRET" not in blob
    assert settings.API_SECRET_KEY not in blob


def test_run_endpoint_delegates_to_run_once(monkeypatch):
    async def fake_run_once(client=None, since=None, dry_run=None):
        return {"called": True, "since": since.isoformat() if since else None,
                "dry_run": dry_run}

    monkeypatch.setattr(iw, "run_once", fake_run_once)
    r = client.post("/api/v1/invoices/run?since=2026-11-01&dry_run=false",
                    headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"called": True, "since": "2026-11-01T00:00:00+00:00",
                        "dry_run": False}


def test_run_endpoint_rejects_bad_since():
    r = client.post("/api/v1/invoices/run?since=not-a-date", headers=AUTH)
    assert r.status_code == 422   # pydantic query pattern -> never hits handler
