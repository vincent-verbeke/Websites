"""Invoice watch admin API (mounted at {API_V1_STR}/invoices).

Endpoints (all Bearer `API_SECRET_KEY`, open only while the secret is unset —
the `require_invoice_token` convention, same as mail_agent's require_mail_token):

- GET  /status   effective flags + upn + last run date (NEVER any secret)
- POST /run      run one pass immediately (the manual FIRST-TEST trigger):
                 ?since=YYYY-MM-DD (optional, else lookback window) &
                 dry_run=true|false (optional, else settings default)

The daily LOOP itself is gated by INVOICE_WATCH_ENABLED (default OFF) in
main.py's lifespan; the F4 payment summary gate (INVOICE_PAYMENT_SUMMARY_ENABLED)
is enforced inside invoice_watch.run_once() which /run calls.

Feature spec: docs/features/invoice-watch-daily.md
"""
from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status

from app.core.config import settings
from app.services import invoice_watch as invoice_watch_service


def require_invoice_token(authorization: str | None = Header(None)) -> None:
    """Bearer API_SECRET_KEY; open when the secret is unset (local dev)."""
    if not settings.API_SECRET_KEY:
        return
    if authorization != f"Bearer {settings.API_SECRET_KEY}":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Valid Bearer token required")


router = APIRouter(prefix="/invoices", tags=["InvoiceWatch"],
                   dependencies=[Depends(require_invoice_token)])


@router.get("/status")
async def invoice_status() -> dict:
    """Effective config + last run date. Flags and mailbox only — no Bexio
    credentials, no tokens, no recipient addresses beyond the UPN."""
    return {
        "enabled": settings.INVOICE_WATCH_ENABLED,
        "dry_run": settings.INVOICE_WATCH_DRY_RUN,
        "payment_summary_enabled": settings.INVOICE_PAYMENT_SUMMARY_ENABLED,
        "upn": invoice_watch_service.resolve_upn(),
        "run_at": settings.INVOICE_WATCH_RUN_AT,
        "timezone": settings.INVOICE_WATCH_TZ,
        "lookback_h": settings.INVOICE_WATCH_LOOKBACK_H,
        "onedrive_folder": settings.INVOICE_WATCH_ONEDRIVE_FOLDER,
        "last_run": invoice_watch_service.last_run,
    }


@router.post("/run")
async def run_now(
    since: str | None = Query(
        default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="YYYY-MM-DD; omit to use INVOICE_WATCH_LOOKBACK_H",
    ),
    dry_run: bool | None = Query(
        default=None,
        description="override settings.INVOICE_WATCH_DRY_RUN for this call",
    ),
) -> dict:
    """One immediate pass (manual test trigger). Dry-run reports only; apply
    mode downloads + uploads into the OneDrive store. 403s (missing Entra
    consent) surface with the required-permission hint."""
    since_dt = None
    if since:
        since_dt = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=UTC)
    try:
        return await invoice_watch_service.run_once(since=since_dt,
                                                    dry_run=dry_run)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=str(exc)) from exc
    except Exception as exc:  # surface run errors to the caller
        raise HTTPException(status_code=500,
                            detail=f"{type(exc).__name__}: {exc}"[:300]) from exc
