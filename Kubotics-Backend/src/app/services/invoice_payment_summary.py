"""F4: daily "payments needed" email from Bexio purchase bills.

docs/features/invoice-watch-daily.md. Called from invoice_watch.run_once()
AFTER the filing step and from POST /api/v1/invoices/run — both check
INVOICE_PAYMENT_SUMMARY_ENABLED first (this module itself never checks the
flag: it is a pure "analyse + maybe send" unit, easy to test).

Business rule (Vincent): most purchase bills are credit-card paid UPFRONT,
so the summary must analyse, not just list: bills with pending_amount > 0
NEED payment, everything else is context ("already paid incl. credit-card
auto-paid"). HARD REQUIREMENT: when nothing needs payment, NOTHING is
emailed ({"sent": false, "reason": "no open bills"}).

Bexio auth: headless refresh-token grant (same flow + redirect_uri as the
local invoice_automation bexio_client). The refreshed access token is NEVER
persisted anywhere — held in memory for the pass only. No new dependencies:
httpx only.

Test seam: run_once(client=...) accepts an httpx.AsyncClient built on
httpx.MockTransport; the send seam is m365_service.send_confirmation_email
(monkeypatched in tests).
"""
from __future__ import annotations

import html
import logging
from datetime import date

import httpx

from app.core.config import settings
from app.services.m365_service import m365_service

logger = logging.getLogger(__name__)

#: Same redirect_uri as the local bexio_client (registered OAuth redirect;
#: the headless flow never opens a browser, the value just must MATCH).
BEXIO_REDIRECT_URI = "http://localhost:8000/api/v1/bexio/callback"

#: Auth failure message — surfaced verbatim to the operator (token rotation
#: is the expected cause; fix = refresh BEXIO_REFRESH_TOKEN in the env).
BEXIO_AUTH_ERROR = "BEXIO_REFRESH_TOKEN invalid/rotated"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=30.0)


async def get_bexio_token(client: httpx.AsyncClient) -> str:
    """Headless refresh_token grant -> access_token (nothing persisted).

    400/401 (or a tokenless body) => BEXIO_AUTH_ERROR, clear and actionable.
    """
    resp = await client.post(
        settings.BEXIO_TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "client_id": settings.BEXIO_CLIENT_ID,
            "client_secret": settings.BEXIO_CLIENT_SECRET,
            "refresh_token": settings.BEXIO_REFRESH_TOKEN,
            "redirect_uri": BEXIO_REDIRECT_URI,
        },
    )
    if resp.status_code in (400, 401):
        raise RuntimeError(f"{BEXIO_AUTH_ERROR} (token endpoint HTTP {resp.status_code})")
    if resp.status_code != 200:
        raise RuntimeError(
            f"Bexio token endpoint failed (HTTP {resp.status_code}): {resp.text[:200]}"
        )
    token = (resp.json() or {}).get("access_token")
    if not token:
        raise RuntimeError(f"{BEXIO_AUTH_ERROR} (no access_token in response)")
    return str(token)


async def fetch_bills(client: httpx.AsyncClient) -> list[dict]:
    """ALL purchase bills: GET /4.0/purchase/bills?page=N&limit=100,
    paginated via paging.page_count. Field access is defensive (.get) —
    Bexio bill payloads vary by bill state."""
    token = await get_bexio_token(client)
    headers = {"Authorization": f"Bearer {token}"}
    bills: list[dict] = []
    page = 1
    while True:
        resp = await client.get(
            f"{settings.BEXIO_API_BASE}/4.0/purchase/bills",
            params={"page": page, "limit": 100},
            headers=headers,
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Bexio purchase/bills failed (HTTP {resp.status_code}): "
                f"{resp.text[:200]}"
            )
        data = resp.json() or {}
        bills.extend(data.get("data") or [])
        paging = data.get("paging") or {}
        try:
            page_count = int(paging.get("page_count") or 1)
        except (TypeError, ValueError):
            page_count = 1
        if page >= page_count:
            return bills
        page += 1


def _pending_float(bill: dict) -> float:
    """pending_amount (string or number) -> float; unparsable/missing -> 0.0."""
    raw = bill.get("pending_amount")
    if raw is None or raw == "":
        return 0.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def classify_bills(bills: list[dict]) -> tuple[list[dict], list[dict]]:
    """(needs_payment, paid): pending > 0 needs payment; 0/missing = paid
    (most are credit-card paid upfront — hence the 'already paid' context
    line in the summary)."""
    needs: list[dict] = []
    paid: list[dict] = []
    for bill in bills:
        (needs if _pending_float(bill) > 0 else paid).append(bill)
    return needs, paid


def _bill_currency(bill: dict) -> str:
    return str(bill.get("currency_code") or bill.get("base_currency_code") or "")


def build_summary_html(
    needs: list[dict], paid: list[dict], bills: list[dict]
) -> str:
    """HTML table of the bills that need payment, overdue FIRST.

    Header: "N invoice(s) need payment (M overdue), total X"; second line:
    "K bills already paid (incl. credit-card auto-paid)"; footer: source +
    date. vendor_ref / supplier id are escaped (mail body = untrusted data).
    """
    ordered = sorted(needs, key=lambda b: 0 if b.get("overdue") else 1)
    overdue_n = sum(1 for b in needs if b.get("overdue"))
    total = sum(_pending_float(b) for b in needs)
    currency = _bill_currency(needs[0]) if needs else ""
    total_str = f"{total:.2f} {currency}".strip() if currency else f"{total:.2f}"

    rows = []
    for b in ordered:
        vendor = html.escape(str(b.get("vendor_ref") or "-"))
        supplier = html.escape(str(b.get("supplier_id") or "-"))
        flag = "OVERDUE" if b.get("overdue") else "due"
        amount = f"{_pending_float(b):.2f} {_bill_currency(b)}".strip()
        rows.append(
            f"<tr><td>{vendor}</td><td>{supplier}</td><td>{flag}</td>"
            f"<td style='text-align:right'>{amount}</td></tr>"
        )
    table = (
        "<table border='1' cellpadding='6' cellspacing='0' "
        "style='border-collapse:collapse;font-family:sans-serif;font-size:14px'>"
        "<tr><th>Vendor ref</th><th>Supplier id</th><th>Due / Overdue</th>"
        "<th>Pending amount</th></tr>"
        + "".join(rows)
        + "</table>"
    )
    return (
        f"<p style='font-family:sans-serif'>"
        f"<strong>{len(needs)} invoice(s) need payment ({overdue_n} overdue), "
        f"total {total_str}</strong></p>"
        f"<p style='font-family:sans-serif'>{len(paid)} bills already paid "
        f"(incl. credit-card auto-paid)</p>"
        f"{table}"
        f"<p style='font-family:sans-serif;color:#666'>"
        f"Source: Bexio purchase bills, {date.today().isoformat()}</p>"
    )


async def run_once(client: httpx.AsyncClient | None = None) -> dict:
    """Analyse Bexio bills; email the summary ONLY when payment is needed.

    Returns {"sent": False, "reason": "no open bills"} and sends NOTHING
    when no bill has pending_amount > 0 (hard requirement — the mailbox
    must stay quiet on all-paid days). Gate (INVOICE_PAYMENT_SUMMARY_ENABLED)
    lives at the CALLERS: invoice_watch.run_once() and POST /invoices/run.
    """
    own_client = client is None
    if own_client:
        client = _client()
    try:
        bills = await fetch_bills(client)
        needs, paid = classify_bills(bills)
        if not needs:
            logger.info("[invoice-payment] no open bills (%d paid) — no email",
                        len(paid))
            return {"sent": False, "reason": "no open bills",
                    "needs_payment": 0, "paid": len(paid)}

        body_html = build_summary_html(needs, paid, bills)
        recipient = settings.INVOICE_PAYMENT_SUMMARY_TO or m365_service.organizer_email
        subject = f"[Invoices] {len(needs)} payment(s) due — daily summary"
        ok = await m365_service.send_confirmation_email(recipient, subject, body_html)
        overdue_n = sum(1 for b in needs if b.get("overdue"))
        logger.info("[invoice-payment] summary sent=%s: %d need payment "
                    "(%d overdue), %d paid", bool(ok), len(needs), overdue_n,
                    len(paid))
        return {"sent": bool(ok), "needs_payment": len(needs),
                "overdue": overdue_n, "paid": len(paid)}
    finally:
        if own_client:
            await client.aclose()
