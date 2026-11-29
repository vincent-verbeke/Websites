"""Public website contact-form email endpoint (replaces api.akuris.ch/mail/send-email).

Mounted at:
  - POST {API_V1_STR}/public/contact-email
  - POST /mail/send-email (legacy path alias)

Security guardrails (defense in depth):
1. Token authentication (`CONTACT_FORM_TOKEN`) via `X-Form-Token` or
   `Authorization: Bearer <token>` using constant-time comparison.
2. Strict server-side recipient allowlist (`CONTACT_FORM_ALLOWED_RECIPIENTS`)
   so the endpoint can NEVER be abused as an open email relay to external
   addresses even if the frontend token is extracted from the JS bundle.
3. Per-IP sliding-window rate limiting + honeypot + HTML-escaped text body.
"""
from __future__ import annotations

import html
import logging
import re
import secrets
import time
from collections import defaultdict

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field

from app.core.config import settings
from app.services.m365_service import m365_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ContactFormEmail"])
legacy_mail_router = APIRouter(tags=["ContactFormEmail"])

_EMAIL_LINE_RE = re.compile(
    r"^\s*Email:\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\s*$",
    re.IGNORECASE | re.MULTILINE,
)

# Process-local IP sliding window for abuse protection
_ip_hits: dict[str, list[float]] = defaultdict(list)


def reset_rate_limits() -> None:
    """Test helper to clear in-memory rate-limit counters."""
    _ip_hits.clear()


def _allowed_recipients() -> set[str]:
    return {
        addr.strip().lower()
        for addr in (settings.CONTACT_FORM_ALLOWED_RECIPIENTS or "").split(",")
        if "@" in addr.strip()
    }


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip() or "unknown"
    return (request.client.host if request.client else None) or "unknown"


def _check_rate_limit(ip: str, now: float | None = None) -> None:
    now_ts = time.monotonic() if now is None else now
    window = max(1, settings.CONTACT_FORM_RATE_LIMIT_WINDOW_S)
    cap = max(1, settings.CONTACT_FORM_RATE_LIMIT_MAX)
    cutoff = now_ts - window
    bucket = [t for t in _ip_hits[ip] if t > cutoff]
    if len(bucket) >= cap:
        _ip_hits[ip] = bucket
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many form submissions. Please try again later.",
        )
    bucket.append(now_ts)
    _ip_hits[ip] = bucket


def require_contact_form_token(
    x_form_token: str | None = Header(default=None, alias="X-Form-Token"),
    authorization: str | None = Header(default=None),
) -> None:
    """Validate fixed form token from X-Form-Token or Bearer header."""
    expected = (settings.CONTACT_FORM_TOKEN or "").strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Contact form token is not configured",
        )
    provided = (x_form_token or "").strip()
    if not provided and authorization and authorization.lower().startswith("bearer "):
        provided = authorization[7:].strip()
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Valid X-Form-Token or Bearer token required",
        )


class ContactEmailRequest(BaseModel):
    to: list[EmailStr] = Field(min_length=1, max_length=5)
    subject: str = Field(min_length=1, max_length=250)
    body_text: str = Field(min_length=1, max_length=8000)
    reply_to: EmailStr | None = None
    website: str | None = Field(default=None, max_length=120)
    honeypot: str | None = Field(default=None, max_length=256)


def _format_html_body(payload: ContactEmailRequest) -> str:
    escaped_text = html.escape(payload.body_text)
    site_line = (
        f"<p style='color:#666;font-size:12px;'>Website: {html.escape(payload.website)}</p>"
        if payload.website
        else ""
    )
    return (
        "<div style=\"font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#111;\">"
        f"{site_line}"
        f"<pre style=\"font-family:inherit;white-space:pre-wrap;margin:0;\">{escaped_text}</pre>"
        "</div>"
    )


def _extract_reply_to(payload: ContactEmailRequest) -> str | None:
    if payload.reply_to:
        return str(payload.reply_to).strip()
    match = _EMAIL_LINE_RE.search(payload.body_text or "")
    return match.group(1).strip() if match else None


async def _handle_contact_email(
    payload: ContactEmailRequest,
    request: Request,
) -> dict[str, str]:
    # Silent drop on bot honeypot fill
    if payload.honeypot and payload.honeypot.strip():
        logger.info("[contact-email] honeypot triggered, dropping submission")
        return {"status": "sent"}

    allowed = _allowed_recipients()
    normalized_to: list[str] = []
    for addr in payload.to:
        norm = str(addr).strip().lower()
        if norm not in allowed:
            logger.warning("[contact-email] rejected non-allowlisted recipient: %s", norm)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Recipient address is not in the allowed contact-form list",
            )
        if norm not in normalized_to:
            normalized_to.append(norm)

    _check_rate_limit(_client_ip(request))

    clean_subject = re.sub(r"[\r\n]+", " ", payload.subject).strip()
    body_html = _format_html_body(payload)
    reply_to = _extract_reply_to(payload)

    try:
        ok = await m365_service.send_email(
            to_recipients=normalized_to,
            subject=clean_subject,
            body_html=body_html,
            reply_to=reply_to,
        )
    except Exception as exc:
        logger.error("[contact-email] Graph dispatch error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to dispatch contact form email",
        ) from exc

    if not ok:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Mail provider rejected contact form email",
        )

    return {"status": "sent"}


@router.post(
    "/public/contact-email",
    dependencies=[Depends(require_contact_form_token)],
)
async def send_contact_email(payload: ContactEmailRequest, request: Request) -> dict[str, str]:
    return await _handle_contact_email(payload, request)


@legacy_mail_router.post(
    "/send-email",
    dependencies=[Depends(require_contact_form_token)],
)
async def send_contact_email_legacy(payload: ContactEmailRequest, request: Request) -> dict[str, str]:
    return await _handle_contact_email(payload, request)
