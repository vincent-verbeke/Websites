"""IBKR MCP backend connector — read-only account feed + online re-auth.

Ported 1:1 from the proven reference code (Vincent 2026-11-14 requirement:
"this MCP should run in the Kubotics Backend and if Auth is needed once more it
needs to be done online ... it is critical that this now works stable"):

  * ``refresh()`` semantics from ``~/.local/bin/ibkr_mcp.py`` — serialized
    refresher, re-read AFTER the lock, freshness margin FRESH_MARGIN_S=45,
    force bypass on 401, ``SystemExit(f"refresh failed: {status}")`` on failure.
    IBKR refresh tokens are single-use (rotation); the whole token family was
    revoked on 2026-11-13 when three processes raced. This module is the ONLY
    refresher in the backend (one asyncio task, one process — see docs).
  * OAuth auth-code + PKCE (S256) flow from ``ibkr_mcp_reauth.py`` /
    ``ibkr_mcp_login.py`` — same authorize query (incl. ``resource=EP``),
    same form-encoded code exchange.
  * ``burst()`` / ``merged()`` semantics from
    ``ros2_reusable_stack/scripts/ibkr/ibkr_mcp_feed.py`` — burst at most every
    BURST_EVERY_S, cache the result, merge into the payload, never raise.

Stability constraints (docs/IBKR_MCP_BACKEND.md — hard rules):
  * READ-ONLY tools + the staged-review instruction trio only: an explicit
    allowlist resolved by assert_allowed_tool() (Phase C §10). create/delete
    order instructions REQUIRE flow_type=REVIEW_AND_APPROVE at the call site;
    every other order/write tool name (submit/cancel/modify/place/preview/…)
    is rejected before any network call (C3: never live orders, never
    AUTONOMOUS). The tools/call path CANNOT be pointed elsewhere.
  * Single serialized refresher + freshness reuse (no refresh-token races).
  * Token values are NEVER logged and NEVER returned by any endpoint.
  * ``merged()`` NEVER raises: on refresh/burst failure it falls back to the
    last good burst, else to the previous payload untouched.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
import urllib.parse
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.ibkr import TOKEN_ROW_ID, IbkrMcpAuthState, IbkrMcpToken
from app.models.tasks import DeviceSnapshotCache

logger = logging.getLogger(__name__)

# --- proven constants (ibkr_mcp.py / ibkr_mcp_reauth.py / ibkr_mcp_feed.py) ---
EP = "https://api.ibkr.com/v1/api/mcp-public"
ISSUER = "https://api.ibkr.com"
TOKEN_URL = f"{ISSUER}/oauth2/api/v1/token"
AUTHORIZE_URL = f"{ISSUER}/oauth2/authorize"
PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "kubotics-backend-ibkr", "version": "1.0"}

FRESH_MARGIN_S = 45  # reuse an access token with more than this left (2026-11-13 fix)
# Rotation robustness (2026-12-29 root-cause fix): the 2026-12-29 outage began
# with a ReadTimeout on the token endpoint during an IBKR incident (503 storm)
# — the rotation response was lost, the stored single-use refresh token was
# left consumed, and every later attempt got HTTP 400 (family dead -> re-auth).
# A longer token timeout + one in-lock retry on "no response" shrink that
# window; after repeated terminal rejections we stop hammering IBKR (backoff)
# and push ONE WhatsApp re-auth link instead of failing silently for hours.
TOKEN_TIMEOUT_S = 120  # token-endpoint POST timeout (rotation must survive slow IBKR)
RETRY_DELAY_S = 2  # pause before the in-lock retry after "no response"
REFRESH_BACKOFF_AFTER = 3  # consecutive failures before attempts pause
REFRESH_BACKOFF_S = 900  # pause length (force=True still bypasses)
BURST_EVERY_S = 60  # one read-only burst per minute (dev-PC feed parity)
BURST_CACHE_MAX_AGE_S = 900  # fall back to the last good burst for up to 15 min
STATE_TTL_S = 600  # pending phone re-auth (PKCE state) TTL, ~10 min, single use
DATASET = "ibkr_investments"  # DeviceSnapshotCache row shared with the dev-PC pusher
SOURCE = "backend-ibkr-mcp"

# Hard allowlist: the ONLY tools this module may ever call for pure reads (C3).
READ_ONLY_TOOLS = frozenset(
    {
        "get_account_summary",
        "get_account_balances",
        "get_account_positions",
        "get_account_orders",
        "get_order_instructions",
        # dev-PC parity: daily_invest / ibkr_watch_static read live quotes
        # through the cloud proxy (pure market-data read, no order semantics).
        "get_price_snapshot",
    }
)
# Phase C (docs/IBKR_MCP_BACKEND.md §10): the staged-review instruction trio is
# the ONLY non-read exception — REVIEW_AND_APPROVE order *instructions* staged
# for Vincent to review & submit in IBKR. create/delete additionally REQUIRE
# flow_type=REVIEW_AND_APPROVE at every call site (see assert_allowed_tool).
INSTRUCTION_TOOLS = frozenset(
    {
        "create_order_instruction",
        "delete_order_instruction",
        "get_order_instructions",
    }
)
# The two flow-restricted members: never callable without this exact flow.
INSTRUCTION_WRITE_TOOLS = frozenset(
    {"create_order_instruction", "delete_order_instruction"}
)
REVIEW_AND_APPROVE = "REVIEW_AND_APPROVE"
# Defense in depth: reject order/write-looking names even before the allowlist.
_ORDER_TOOL_HINTS = (
    "place",
    "submit",
    "cancel",
    "replace",
    "delete",
    "create",
    "buy",
    "sell",
    "transfer",
    "close",
    "write",
)

_active_order_status = (
    "active",
    "submitted",
    "presubmitted",
    "pendingsubmit",
    "apipending",
    "new",
    "open",
)
# review-queue instructions in a terminal state are never "pending approval"
_terminal_instruction = (
    "filled",
    "cancelled",
    "canceled",
    "deleted",
    "rejected",
    "inactive",
)

# Process-local burst cache + refresher lock (see _refresh_lock below).
_last_burst: dict | None = None
_last_burst_ok_at: float = 0.0

# Process-local refresh health (diagnostics surfaced by GET /auth/status;
# never contains token values). Reset by every successful token save — a
# completed re-auth (exchange_code -> save_tokens) clears the dead state.
_refresh_fail_count = 0
_refresh_error: str | None = None  # "400" / "0" (token-endpoint outcome)
_refresh_error_at: float | None = None
_reauth_alerted = False


def _reset_refresh_state() -> None:
    """Clear the failure/alert bookkeeping (tests + successful saves)."""
    global _refresh_fail_count, _refresh_error, _refresh_error_at, _reauth_alerted
    _refresh_fail_count = 0
    _refresh_error = None
    _refresh_error_at = None
    _reauth_alerted = False


def _record_refresh_failure(status: str) -> None:
    global _refresh_fail_count, _refresh_error, _refresh_error_at
    _refresh_fail_count += 1
    _refresh_error = status
    _refresh_error_at = time.time()
_refresh_lock_obj: asyncio.Lock | None = None
_refresh_lock_loop: asyncio.AbstractEventLoop | None = None


def _now() -> datetime:
    return datetime.now(UTC)


def feed_enabled() -> bool:
    """True when the feature flag is on — gates the feed (poller), the
    refresh endpoint and the read/instruction endpoints.

    The feed deliberately does NOT require a redirect URI: the cloud can own
    the MCP flow (reads + staged review instructions) with tokens imported
    into the DB, no OAuth callback configured (Phase C, §10).
    """
    return bool(settings.IBKR_MCP_ENABLED)


def auth_ready() -> bool:
    """feed_enabled AND a public callback URI — gates the online OAuth flow
    (POST /auth/start, GET /auth/callback, DCR)."""
    return bool(settings.IBKR_MCP_ENABLED and settings.IBKR_MCP_REDIRECT_URI)


def _refresh_lock() -> asyncio.Lock:
    """Per-event-loop refresh lock.

    One refresher at a time inside this process (the asyncio-lock + re-read
    recipe the brief prescribes); the ECS task runs a single process, so the
    backend as a whole has exactly one rotating refresher — the guarantee the
    dev-PC helper got from flock. Bound lazily so repeated event loops (tests)
    never share a stale lock object.
    """
    global _refresh_lock_obj, _refresh_lock_loop
    loop = asyncio.get_running_loop()
    if _refresh_lock_obj is None or _refresh_lock_loop is not loop:
        _refresh_lock_obj = asyncio.Lock()
        _refresh_lock_loop = loop
    return _refresh_lock_obj


# ---------------------------------------------------------------------------
# Token store (Postgres, singleton row; atomic single-commit writes; no logging)
# ---------------------------------------------------------------------------
def _row_to_dict(row: IbkrMcpToken) -> dict:
    return {
        "access_token": row.access_token,
        "refresh_token": row.refresh_token,
        "expires_at": row.expires_at,
        "scope": row.scope,
        "token_type": row.token_type,
        "last_refresh_at": row.last_refresh_at,
    }


async def _load_token_row(db) -> IbkrMcpToken | None:
    res = await db.execute(select(IbkrMcpToken).where(IbkrMcpToken.id == TOKEN_ROW_ID))
    return res.scalars().first()


async def load_tokens(db) -> dict | None:
    """Current token dict (values stay in-process — never logged, never exposed)."""
    row = await _load_token_row(db)
    return _row_to_dict(row) if row is not None else None


async def save_tokens(db, tok: dict) -> dict:
    """Atomically persist a token response (one row, one flush, one commit).

    Mirrors the helper's atomic file replace: readers see either the old or the
    new token, never a half-written state. Never logs any token value.
    Any successful save (rotation OR re-auth callback) clears the refresh
    failure state — the stored authorization is valid again.
    """
    _reset_refresh_state()
    now = _now()
    expires_at = None
    expires_in = tok.get("expires_in")
    if expires_in is not None:
        try:
            expires_at = now + timedelta(seconds=float(expires_in))
        except (TypeError, ValueError):
            expires_at = None
    row = await _load_token_row(db)
    if row is None:
        row = IbkrMcpToken(
            id=TOKEN_ROW_ID,
            access_token=tok.get("access_token") or "",
            refresh_token=tok.get("refresh_token") or "",
            expires_at=expires_at,
            scope=tok.get("scope"),
            token_type=tok.get("token_type") or "Bearer",
            last_refresh_at=now,
        )
        db.add(row)
    else:
        if tok.get("access_token"):
            row.access_token = tok["access_token"]
        if tok.get("refresh_token"):
            row.refresh_token = tok["refresh_token"]
        if expires_at is not None:
            row.expires_at = expires_at
        if tok.get("scope"):
            row.scope = tok["scope"]
        if tok.get("token_type"):
            row.token_type = tok["token_type"]
        row.last_refresh_at = now
    await db.commit()
    return _row_to_dict(row)


def _remaining_s(tokens: dict) -> float:
    """Seconds until expiry (negative when expired/unknown)."""
    expires_at = tokens.get("expires_at")
    if not expires_at:
        return -1e9
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return (expires_at - _now()).total_seconds()


async def import_tokens(
    access_token: str,
    refresh_token: str,
    expires_in: int,
    scope: str | None,
    token_type: str = "Bearer",
) -> dict:
    """Upsert the singleton token row exactly like save_tokens (Phase C §10).

    Operational token import for Vincent's script/tests — NOT exposed as an
    HTTP endpoint (no new attack surface). Atomic single-row commit:
    ``expires_at = now + expires_in``, ``last_refresh_at = now``. Never logs
    any token value; the returned dict stays in-process like load_tokens().
    """
    async with AsyncSessionLocal() as db:
        return await save_tokens(
            db,
            {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "expires_in": expires_in,
                "scope": scope,
                "token_type": token_type,
            },
        )


# ---------------------------------------------------------------------------
# HTTP primitives (httpx; tests monkeypatch these — no network in tests)
# ---------------------------------------------------------------------------
async def _post_form(url: str, data: dict, timeout: float = 45) -> tuple[int, dict]:
    """RFC 6749 form-encoded POST (IBKR returns 415 for JSON token requests —
    proven 2026-11-08). Returns (status, parsed JSON). NEVER logs ``data``."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                url,
                data=data,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
            )
    except httpx.HTTPError as exc:
        logger.warning("[ibkr-mcp] endpoint unreachable (%s)", type(exc).__name__)
        return 0, {}
    try:
        return resp.status_code, resp.json() or {}
    except ValueError:
        return resp.status_code, {}


async def _post_mcp(payload: dict, tok: str, sid: str | None = None,
                    timeout: float = 45) -> tuple[int, dict, dict]:
    """POST a JSON-RPC payload to the MCP endpoint; returns (status, parsed, headers).

    Parses SSE (text/event-stream) and plain JSON bodies like the proven helper.
    """
    headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if sid:
        headers["Mcp-Session-Id"] = sid
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(EP, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        logger.warning("[ibkr-mcp] MCP endpoint unreachable (%s)", type(exc).__name__)
        return 0, {}, {}
    return resp.status_code, parse_body(resp.text, resp.headers.get("content-type")), dict(
        resp.headers
    )


def parse_body(body: str, content_type: str | None) -> dict:
    """SSE or JSON body -> last JSON object (port 1:1 from ibkr_mcp.py)."""
    if "text/event-stream" in (content_type or ""):
        out = []
        for line in (body or "").splitlines():
            if line.startswith("data:"):
                try:
                    out.append(json.loads(line[5:].strip()))
                except ValueError:
                    pass
        return out[-1] if out else {}
    try:
        return json.loads(body or "") or {}
    except ValueError:
        return {}


def _header(headers: dict, name: str) -> str | None:
    """Case-insensitive header lookup (Mcp-Session-Id casing differs per server)."""
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return None


# ---------------------------------------------------------------------------
# refresh() — the 2026-11-13 revocation fix, ported 1:1
# ---------------------------------------------------------------------------
async def refresh(force: bool = False, db=None) -> dict:
    """Valid access token, rotating the single-use refresh token only when needed.

    Contract (identical to ~/.local/bin/ibkr_mcp.py refresh()):
      * exactly one refresher at a time (asyncio lock; single-process ECS task
        = the cross-process guarantee flock gave on the dev PC),
      * the winner re-reads the token row AFTER acquiring the lock, so a waiter
        picks up the rotation the winner just saved instead of replaying a
        consumed refresh token (never race the rotation!),
      * a token with more than FRESH_MARGIN_S left is reused untouched,
      * force=True skips the freshness shortcut (caller saw a 401),
      * after REFRESH_BACKOFF_AFTER consecutive failures, non-force calls pause
        REFRESH_BACKOFF_S without touching the network (the stored token is
        dead — hammering IBKR every 60 s only adds rate-limit noise);
      * failure raises SystemExit("refresh failed: {status}") — callers must
        catch it (merged()/poll loop/endpoints do).
    """
    async with _refresh_lock():
        if (
            not force
            and _refresh_fail_count >= REFRESH_BACKOFF_AFTER
            and _refresh_error_at is not None
            and time.time() - _refresh_error_at < REFRESH_BACKOFF_S
        ):
            raise SystemExit(f"refresh failed: {_refresh_error} (backoff)")
        if db is not None:
            return await _refresh_locked(force, db)
        async with AsyncSessionLocal() as own_db:
            return await _refresh_locked(force, own_db)


async def _refresh_locked(force: bool, db) -> dict:
    global _reauth_alerted  # flipped once when a dead token schedules the alert
    tokens = await load_tokens(db)
    if not tokens or not tokens.get("refresh_token"):
        raise SystemExit("refresh failed: no refresh token stored (re-auth required)")
    if not force and tokens.get("access_token") and tokens.get("expires_at") \
            and _remaining_s(tokens) > FRESH_MARGIN_S:
        return tokens  # still valid: no rotation needed
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": tokens.get("refresh_token") or "",
        "client_id": settings.IBKR_MCP_CLIENT_ID,
        "resource": EP,
    }
    status, body = await _post_form(TOKEN_URL, payload, timeout=TOKEN_TIMEOUT_S)
    if status == 0:
        # Rotation in doubt: the request may have reached IBKR (which would
        # have consumed the stored single-use RT) even though no response
        # arrived. One immediate retry inside the lock: if the first attempt
        # never reached IBKR this saves the family; if it DID rotate, the new
        # RT was lost with the response and the stored one is already dead —
        # retrying cannot make that worse (2026-12-29 outage root cause).
        logger.warning("[ibkr-mcp] token endpoint unreachable — rotation in doubt, retrying once")
        await asyncio.sleep(RETRY_DELAY_S)
        status, body = await _post_form(TOKEN_URL, payload, timeout=TOKEN_TIMEOUT_S)
    tok = body if isinstance(body, dict) else {}
    if status == 200 and tok.get("access_token"):
        if "refresh_token" not in tok:
            tok["refresh_token"] = tokens.get("refresh_token")
        return await save_tokens(db, tok)  # save clears failure state
    # Never include response bodies here — status only (no token leakage).
    logger.warning("[ibkr-mcp] token refresh rejected: HTTP %s", status)
    _record_refresh_failure(str(status))
    if status == 400 and not _reauth_alerted and auth_ready():
        # Terminal: IBKR rejected the stored refresh token — only a phone
        # re-auth can recover. ONE WhatsApp push with a fresh link (created
        # and sent as a task so the feed loop never blocks on messaging).
        # Flag set HERE, before the task runs, so two quick failures can
        # never double-schedule the alert.
        _reauth_alerted = True
        asyncio.create_task(_alert_reauth_once())
    raise SystemExit(f"refresh failed: {status}")


async def _alert_reauth_once() -> None:
    """One-shot WhatsApp alert with a fresh 10-minute phone re-auth link.

    Alerting must never break refresh: every failure is logged and swallowed.
    Dedup happens at the SCHEDULE site (the 400 path sets _reauth_alerted
    before create_task, so two quick failures can never double-send) — this
    task must NOT re-check that flag or it would always return immediately
    (bug fixed 2026-12-29: the alert could never fire).
    """
    global _reauth_alerted
    _reauth_alerted = True
    try:
        async with AsyncSessionLocal() as db:
            _state, authorize_url = await create_auth_state(db)
        from app.services.whatsapp_service import whatsapp_service  # local: cycle-safe

        recipient = next(
            (s.strip() for s in settings.NEEDLE_OPERATOR_SENDERS.split(",") if s.strip()),
            None,
        )
        if not recipient:
            logger.warning("[ibkr-mcp] re-auth alert: no operator recipient configured")
            return
        text = (
            "🔴 IBKR MCP feed: IBKR rejected our refresh token (re-auth required). "
            "Tap to reconnect (valid 10 min): " + authorize_url
        )
        ok, wamid, _raw = await whatsapp_service.send_text_message(recipient, text)
        logger.info(
            "[ibkr-mcp] re-auth alert whatsapp -> %s (%s)",
            "sent" if ok else "FAILED",
            wamid or "no-wamid",
        )
    except Exception as exc:  # noqa: BLE001 — alerting must never kill refresh
        logger.warning("[ibkr-mcp] re-alert failed: %s", type(exc).__name__)


# ---------------------------------------------------------------------------
# OAuth: PKCE + online (phone) re-auth flow — ported from ibkr_mcp_reauth.py
# ---------------------------------------------------------------------------
def generate_pkce() -> tuple[str, str]:
    """(verifier, challenge) — S256, 32 random bytes, unpadded base64url."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.rstrip(b"=").decode()


def build_authorize_url(state: str, challenge: str) -> str:
    """Authorize URL identical to the proven helpers (incl. resource=EP)."""
    query = {
        "response_type": "code",
        "client_id": settings.IBKR_MCP_CLIENT_ID,
        "redirect_uri": settings.IBKR_MCP_REDIRECT_URI,
        "scope": settings.IBKR_MCP_SCOPE,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": EP,
    }
    return f"{AUTHORIZE_URL}?" + urllib.parse.urlencode(query)


async def create_auth_state(db) -> tuple[str, str]:
    """Persist a fresh PKCE verifier+state (TTL STATE_TTL_S, single use).

    Returns (state, authorize_url) — Vincent opens the URL on his phone; the
    phone then redirects to GET /api/v1/ibkr/auth/callback on this backend.
    """
    verifier, challenge = generate_pkce()
    state = secrets.token_urlsafe(16)
    # opportunistic purge of expired pendings (keeps the table tiny)
    res = await db.execute(select(IbkrMcpAuthState))
    now = _now()
    for row in res.scalars().all():
        created = row.created_at
        if created is not None and created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if created is None or (now - created).total_seconds() > STATE_TTL_S \
                or row.consumed_at is not None:
            await db.delete(row)
    # created_at set in Python (server_default would only materialize in SQL and
    # a fresh ORM instance would read None until refreshed — TTL must not depend
    # on that).
    db.add(IbkrMcpAuthState(state=state, verifier=verifier, created_at=_now()))
    await db.commit()
    return state, build_authorize_url(state, challenge)


async def consume_auth_state(db, state: str) -> str | None:
    """One-shot state validation: unknown / expired / already-used -> None.

    On first sight of a valid state it is burned (consumed_at) BEFORE the code
    exchange, so a replayed callback can never exchange twice.
    """
    if not state:
        return None
    res = await db.execute(select(IbkrMcpAuthState).where(IbkrMcpAuthState.state == state))
    row = res.scalars().first()
    if row is None or row.consumed_at is not None:
        return None
    created = row.created_at
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if created is None or (_now() - created).total_seconds() > STATE_TTL_S:
        await db.delete(row)
        await db.commit()
        return None
    row.consumed_at = _now()
    await db.commit()
    return row.verifier


async def exchange_code(db, code: str, verifier: str) -> dict | None:
    """Auth-code -> tokens (form-encoded, resource=EP), persisted atomically.

    Returns the token dict on success, None on failure. Never logs values.
    """
    status, tok = await _post_form(
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.IBKR_MCP_REDIRECT_URI,
            "client_id": settings.IBKR_MCP_CLIENT_ID,
            "code_verifier": verifier,
            "resource": EP,
        },
    )
    if status == 200 and tok.get("access_token"):
        saved = await save_tokens(db, tok)
        logger.info("[ibkr-mcp] online re-auth OK (scope set, refresh_token=%s)",
                    "yes" if saved.get("refresh_token") else "no")
        return saved
    # Codes are short-lived; response bodies are never logged (may carry detail).
    logger.warning("[ibkr-mcp] code exchange rejected: HTTP %s", status)
    return None


async def auth_status(db) -> dict:
    """GET /ibkr/auth/status payload — status only, never token values.

    ``configured`` reports the FEED gate (IBKR_MCP_ENABLED alone);
    ``redirect_configured`` reports auth_ready (feed + redirect URI), so a
    feed-only deployment still surfaces token health.
    """
    configured = feed_enabled()
    tokens = await load_tokens(db) if configured else None
    fresh = bool(tokens and tokens.get("access_token") and _remaining_s(tokens) > FRESH_MARGIN_S)
    refreshable = bool(tokens and tokens.get("refresh_token"))
    last = tokens.get("last_refresh_at") if tokens else None
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return {
        "configured": configured,
        "redirect_configured": auth_ready(),
        "authorized": bool(tokens and tokens.get("access_token") and (fresh or refreshable)),
        "fresh": fresh,
        "last_refresh_at": last.isoformat() if last else None,
        "redirect_uri": settings.IBKR_MCP_REDIRECT_URI or None,
        # refresh health (2026-12-29): "400" = stored refresh token rejected
        # (phone re-auth required, one WhatsApp alert is sent once), "0" =
        # token endpoint unreachable (rotation retried in-lock).
        "reauth_required": _refresh_error == "400",
        "refresh_error": _refresh_error,
        "refresh_failures": _refresh_fail_count,
    }


async def dynamic_client_registration() -> tuple[int, dict]:
    """RFC 7591-style dynamic client registration — DISABLED by default.

    The proven helpers deliberately REUSE client ba3ab3ee (re-running DCR
    orphans clients and forces fuller consent), and no reference script shows
    IBKR's registration URL — hence IBKR_MCP_DCR_ENABLED=false default and an
    explicit IBKR_MCP_DCR_URL override. See docs/IBKR_MCP_BACKEND.md §DCR.
    Never returns/logs a client_secret value.
    """
    url = settings.IBKR_MCP_DCR_URL or f"{ISSUER}/oauth2/register"
    payload = {
        "client_name": "kubotics-backend",
        "redirect_uris": [settings.IBKR_MCP_REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": settings.IBKR_MCP_SCOPE,
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(url, json=payload, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        logger.warning("[ibkr-mcp] DCR unreachable (%s)", type(exc).__name__)
        return 0, {}
    try:
        body = resp.json() or {}
    except ValueError:
        body = {}
    if isinstance(body, dict):
        body.pop("client_secret", None)  # never propagate secrets outward
    return resp.status_code, body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------------
# MCP session: initialize -> notifications/initialized -> tools/*
# ---------------------------------------------------------------------------
async def rpc(method: str, params: dict | None, tok: str, sid: str | None = None,
              rid: int = 1) -> tuple[int, dict, dict]:
    payload = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        payload["params"] = params
    return await _post_mcp(payload, tok, sid)


async def notify(method: str, params: dict | None, tok: str,
                 sid: str | None = None) -> tuple[int, dict]:
    payload = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        payload["params"] = params
    status, _, headers = await _post_mcp(payload, tok, sid)
    return status, headers


async def open_session() -> tuple[str, str | None]:
    """(access_token, Mcp-Session-Id) for a fresh MCP session.

    refresh() reuses a still-valid access token (serialized rotation), so a
    token revoked mid-life surfaces as HTTP 401: force exactly one rotation
    and retry once before giving up (port from ibkr_mcp_feed._open_session).
    """
    tok = (await refresh())["access_token"]
    st, _res, headers = await rpc(
        "initialize",
        {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO},
        tok=tok,
    )
    if st == 401:
        tok = (await refresh(force=True))["access_token"]
        st, _res, headers = await rpc(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO},
            tok=tok,
        )
    if st != 200:
        raise RuntimeError(f"mcp initialize HTTP {st}")
    sid = _header(headers, "Mcp-Session-Id")
    await notify("notifications/initialized", None, tok=tok, sid=sid)
    return tok, sid


def assert_read_tool(name: str) -> None:
    """C3 hard gate: only the explicit read allowlist may ever be called.

    Any order-creating / write tool name is rejected BEFORE any network call.
    Unchanged semantics for pure-read paths (feed/burst callers).
    """
    lowered = (name or "").strip().lower()
    if not lowered or any(hint in lowered for hint in _ORDER_TOOL_HINTS):
        raise ValueError(f"order/write tool rejected (read-only MCP): {name!r}")
    if name not in READ_ONLY_TOOLS:
        raise ValueError(f"tool not in read-only allowlist: {name!r}")


def assert_allowed_tool(name: str, flow_type: str | None = None) -> None:
    """Full tool gate for every MCP tool-call helper (Phase C §10).

    Resolution order, always BEFORE any network call:
      (a) ``INSTRUCTION_TOOLS`` -> allowed; ``create_order_instruction`` and
          ``delete_order_instruction`` additionally REQUIRE
          flow_type=REVIEW_AND_APPROVE (AUTONOMOUS never passes),
      (b) ``READ_ONLY_TOOLS`` -> allowed,
      (c) any ``_ORDER_TOOL_HINTS`` match -> rejected (submit_order,
          cancel_order, place_*, ...),
      (d) unknown name -> rejected.

    ``get_order_rules``/``get_order_status`` (AUTONOMOUS-restricted) fall
    through to (d) and stay rejected — they are not needed.
    """
    if name in INSTRUCTION_TOOLS:
        if name in INSTRUCTION_WRITE_TOOLS and flow_type != REVIEW_AND_APPROVE:
            raise ValueError(
                f"instruction tool requires flow_type={REVIEW_AND_APPROVE!r}: {name!r}"
            )
        return
    assert_read_tool(name)  # (b)+(c)+(d) for pure reads


async def call_tool(name: str, args: dict | None, tok: str, sid: str | None) -> dict:
    """tools/call for an allowlisted tool -> parsed JSON result.

    The full resolution gate (assert_allowed_tool) runs first — for the
    instruction write tools the flow_type is read from ``args``, so a
    create/delete call without REVIEW_AND_APPROVE is rejected pre-network.
    """
    flow = args.get("flow_type") if isinstance(args, dict) else None
    assert_allowed_tool(name, flow)
    _st, res, _ = await rpc("tools/call", {"name": name, "arguments": args or {}},
                            tok=tok, sid=sid, rid=7)
    out = (res.get("result") or res.get("error") or {})
    txt = " ".join((c.get("text") or "") for c in (out.get("content") or []))
    if out.get("isError"):
        # text first: callers (delete 404 mapping) need the MCP error detail.
        # Truncated, and it never carries token material (server tool error).
        raise RuntimeError(f"{name} isError: {txt[:300]}")
    parsed = json.loads(txt)
    if not isinstance(parsed, dict):
        # IBKR 5xx/error bodies can decode to a plain string (2026-12-29:
        # "'str' object has no attribute 'get'" during their 503 incident).
        # Raise cleanly so merged()/burst fall back instead of crashing.
        raise RuntimeError(f"{name}: non-object MCP payload ({type(parsed).__name__})")
    return parsed


# ---------------------------------------------------------------------------
# Row mapping — ported 1:1 from ibkr_mcp_feed.py (contract §10 keys)
# ---------------------------------------------------------------------------
def _pick(row: dict, *names):
    for n in names:
        if row.get(n) is not None:
            return row.get(n)
    return None


def _map_position(r: dict) -> dict:
    """MCP position row -> gateway-compatible keys (contract §10) + extras."""
    out = {
        "symbol": _pick(r, "contract_description", "symbol", "ticker"),
        "conid": _pick(r, "contract_id", "conid"),
        "mktPrice": _pick(r, "market_price", "mktPrice"),
        "mktValue": _pick(r, "market_value", "mktValue"),
        "position": _pick(r, "position", "qty", "quantity"),
        "currency": r.get("currency"),
        "average_price": r.get("average_price"),
        "unrealized_pnl": r.get("unrealized_pnl"),
    }
    return {k: v for k, v in out.items() if v is not None}


def _map_instruction(r: dict) -> dict:
    """MCP order-instruction row -> compact pending-review entry."""
    out = {
        "id": _pick(r, "id", "instruction_id"),
        "status": r.get("status"),
        "ticker": _pick(r, "contract_description", "symbol", "ticker"),
        "action": _pick(r, "side", "action"),
        "quantity": _pick(r, "quantity", "size"),
        "price": _pick(r, "limit_price", "price"),
        "conid": _pick(r, "contract_id_ex", "contract_id", "conid"),
    }
    return {k: v for k, v in out.items() if v is not None}


def _map_pending_instructions(rows) -> list:
    """Only the instructions that still await review/approval."""
    return [
        _map_instruction(r)
        for r in rows
        if str(r.get("status") or "").lower() not in _terminal_instruction
    ]


def pending_instruction_keys(raw: dict) -> set[tuple[str, str]]:
    """(key, side) keys of NON-terminal pending instructions (Phase C §10).

    Dedupe source for POST /api/v1/ibkr/instructions — mirrors the
    daily_invest skip semantics (``mcp_review_place``): statuses outside
    ``_terminal_instruction`` are "instruction already pending" and must not
    be duplicated. Matches on conid (``contract_id_ex``/``contract_id``/
    ``underlying_contract_id``, like daily_invest) and on symbol when the
    entry was created by ticker.
    """
    keys: set[tuple[str, str]] = set()
    for r in raw.get("instructions") or []:
        if str(r.get("status") or "").lower() in _terminal_instruction:
            continue
        side = str(_pick(r, "side", "action") or "").upper()
        conid = _pick(r, "contract_id_ex", "contract_id", "underlying_contract_id")
        if conid is not None and str(conid):
            keys.add((str(conid), side))
        sym = _pick(r, "contract_description", "symbol", "ticker")
        if sym:
            keys.add((str(sym).upper(), side))
    return keys


def entry_instruction_key(conid, symbol, side: str) -> tuple[str, str]:
    """Same-shape dedupe key for a request entry: (conid or SYMBOL, SIDE).

    Entries without a conid match on the upper-cased symbol — the same row
    fields ``pending_instruction_keys`` emits.
    """
    if conid is not None and str(conid):
        return str(conid), str(side or "").upper()
    return str(symbol or "").strip().upper(), str(side or "").upper()


def instruction_id_of(result) -> str | None:
    """Instruction id out of a create/delete tool result (daily_invest shape:
    ``res["id"]`` or ``res["instruction"]["id"]``). Never raises."""
    if not isinstance(result, dict):
        return None
    iid = result.get("id") or (result.get("instruction") or {}).get("id") \
        or result.get("instruction_id")
    return str(iid) if iid not in (None, "") else None


def looks_not_found(detail: str) -> bool:
    """True when MCP tool output reports 'instruction/order not found'."""
    text = (detail or "").lower()
    return (
        "not found" in text
        or "not_found" in text
        or "does not exist" in text
        or "unknown instruction" in text
        or "no instruction" in text
    )


def result_not_found(result) -> bool:
    """True when a returned tool result (dict) carries a not-found error."""
    if not isinstance(result, dict):
        return False
    for key in ("error", "detail", "message"):
        if looks_not_found(str(result.get(key) or "")):
            return True
    return False


def pending_instructions(raw) -> list:
    """Public view of a get_order_instructions result -> pending review rows.

    Same mapping the feed embeds as ``instructions_pending`` (GET
    /api/v1/ibkr/instructions returns exactly this list).
    """
    if not isinstance(raw, dict):
        return []
    return _map_pending_instructions(raw.get("instructions") or [])


def _map_order(r: dict) -> dict:
    status = str(r.get("status") or "")
    out = {
        "id": _pick(r, "order_id", "id"),
        "conid": _pick(r, "contract_id", "conid"),
        "ticker": _pick(r, "symbol", "ticker", "contract_description"),
        "action": _pick(r, "side", "action"),
        "quantity": _pick(r, "size", "quantity"),
        "price": _pick(r, "price", "limit_price"),
        "status": status or None,
        "order_type": _pick(r, "order_type", "type"),
    }
    return {k: v for k, v in out.items() if v is not None}


def _is_active_order(order: dict) -> bool:
    status = str(order.get("status") or "")
    return not status or any(a in status.lower() for a in _active_order_status)


# ---------------------------------------------------------------------------
# burst() / merged() — never-raising feed semantics
# ---------------------------------------------------------------------------
def _burst_due() -> bool:
    return (time.time() - _last_burst_ok_at) >= BURST_EVERY_S


def _cached_burst() -> dict | None:
    if _last_burst and (time.time() - _last_burst_ok_at) <= BURST_CACHE_MAX_AGE_S:
        return _last_burst
    return None


async def burst(force: bool = False) -> dict:
    """Fresh read-only MCP burst -> {ts, cash_chf, equity_chf, positions,
    orders_active, instructions_pending} (same keys/shape as the dev-PC feed).

    Raises on credential or network problems; ``merged()`` catches everything
    and falls back — burst() itself mirrors the proven feed (SystemExit from
    refresh() propagates to the caller by contract).
    """
    global _last_burst, _last_burst_ok_at
    if not force and not _burst_due():
        raise RuntimeError("burst not due")
    tok, sid = await open_session()

    sm = await call_tool("get_account_summary", None, tok=tok, sid=sid)
    cash = sm.get("total_cash_value")
    equity = sm.get("net_liquidation")
    if cash is None:  # fallback: balances CHF/BASE row
        try:
            bal = await call_tool("get_account_balances", None, tok=tok, sid=sid)
            rows = bal.get("balances") or []
            chf = next((r for r in rows if r.get("currency") in ("CHF", "BASE")), {})
            cash = chf.get("cash_balance")
            equity = equity or chf.get("net_liquidation_value")
        except Exception:  # noqa: BLE001, S110 — optional fallback, feed parity
            pass
    pos = await call_tool("get_account_positions", None, tok=tok, sid=sid)
    orders = await call_tool("get_account_orders", None, tok=tok, sid=sid)
    # review-queue depth: OPTIONAL read — a failure here must never take the
    # cash/positions/orders burst down (None = "unknown", callers keep data).
    instructions = None
    try:
        raw = await call_tool("get_order_instructions", None, tok=tok, sid=sid)
        instructions = _map_pending_instructions(raw.get("instructions") or [])
    except Exception as exc:  # noqa: BLE001 — optional field, burst stays up
        logger.info("[ibkr-mcp] order instructions read failed: %s", type(exc).__name__)

    out = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cash_chf": cash,
        "equity_chf": equity,
        "positions": [_map_position(r) for r in (pos.get("positions") or [])][:12],
        "orders_active": [o for o in (_map_order(r) for r in (orders.get("orders") or []))
                          if _is_active_order(o)][:10],
        "instructions_pending": instructions,
    }
    _last_burst = out
    _last_burst_ok_at = time.time()
    logger.info("[ibkr-mcp] burst ok: positions=%d orders=%d",
                len(out["positions"]), len(out["orders_active"]))
    return out


def _merge_payload(existing: dict, src: dict) -> dict:
    out = dict(existing)
    for key in ("cash_chf", "equity_chf", "positions", "orders_active", "instructions_pending"):
        if src.get(key) is not None:
            out[key] = src[key]
    out["source"] = SOURCE
    out["mcp"] = {"ok": True, "ts": src.get("ts")}
    return out


async def _merged(existing_payload) -> tuple[dict, bool]:
    """(merged payload, backend_contributed) — NEVER raises, any failure falls
    back to the last good burst, else to the previous payload untouched."""
    existing = dict(existing_payload) if isinstance(existing_payload, dict) else {}
    src = None
    try:
        if _burst_due():
            src = await burst()
    except SystemExit as exc:
        # refresh() contract — message carries the HTTP status only, no tokens.
        logger.error("[ibkr-mcp] refresh failed: %s — keeping previous data", exc)
    except Exception as exc:  # noqa: BLE001 — transient network: log, no crash
        logger.warning("[ibkr-mcp] burst failed: %s: %s", type(exc).__name__, exc)
    if src is None:
        src = _cached_burst()
    if not src:
        return existing, False
    return _merge_payload(existing, src), True


async def merged(existing_payload) -> dict:
    """Merge fresh (or cached) backend MCP data into an existing payload.

    Never raises — on refresh/burst failure it falls back to the cache or the
    previous payload, which is returned unchanged.
    """
    payload, _ = await _merged(existing_payload)
    return payload


# ---------------------------------------------------------------------------
# Snapshot writer + scheduled poller (trading_watch-style loop)
# ---------------------------------------------------------------------------
async def _load_snapshot(db) -> DeviceSnapshotCache | None:
    res = await db.execute(
        select(DeviceSnapshotCache).where(DeviceSnapshotCache.dataset == DATASET)
    )
    return res.scalars().first()


async def run_once() -> dict:
    """One poll cycle: burst (if due), merge into the current snapshot row and
    persist with source='backend-ibkr-mcp'.

    Only writes when the backend actually contributed data — if the MCP side
    is down, the dev-PC pusher's row stays untouched (coexistence rule).

    Phase C (§10): feed_enabled but no token row yet => the cycle is skipped
    quietly (one INFO line, no secrets, never raises) — enabling
    IBKR_MCP_ENABLED before importing tokens is harmless.
    """
    if not _burst_due():
        return {"skipped": "burst not due"}
    async with AsyncSessionLocal() as db:
        tokens = await load_tokens(db)
        if not tokens or not tokens.get("refresh_token"):
            logger.info(
                "[ibkr-mcp] no token row yet — skipping poll cycle "
                "(import tokens or complete re-auth)"
            )
            return {"skipped": "no token row"}
        row = await _load_snapshot(db)
        existing = row.payload if row is not None and isinstance(row.payload, dict) else {}
        payload, contributed = await _merged(existing)
        if not contributed:
            return {"skipped": "no backend data"}
        now = _now()
        if row is None:
            db.add(DeviceSnapshotCache(
                dataset=DATASET, source=SOURCE, payload=payload, updated_at=now,
            ))
        else:
            row.source = SOURCE
            row.payload = payload
            row.updated_at = now
        await db.commit()
        logger.info("[ibkr-mcp] snapshot updated (source=%s)", SOURCE)
        return {"ok": True, "ts": payload.get("mcp", {}).get("ts")}


async def poll_loop(interval_s: int | None = None) -> None:
    """Background loop — same shape as trading_watch.watch_loop()."""
    interval = interval_s or settings.IBKR_MCP_POLL_INTERVAL_S
    await asyncio.sleep(5)  # let the app finish booting
    while True:
        try:
            await run_once()
        except asyncio.CancelledError:  # noqa: PERF201
            raise
        except Exception:  # one bad cycle must never kill the loop
            logger.exception("[ibkr-mcp] poll cycle crashed")
        await asyncio.sleep(interval)


def maybe_start_poller() -> asyncio.Task | None:
    """main.py lifespan hook: the poller task when the feed is enabled.

    Gate = feed_enabled() only (Phase C §10): a redirect URI is NOT required
    for the feed — tokens may be imported directly. Disabled => None =>
    NOTHING starts and NOTHING was ever contacted (default-off rule).
    """
    if not feed_enabled():
        return None
    return asyncio.create_task(poll_loop())
