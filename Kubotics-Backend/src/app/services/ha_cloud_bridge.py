"""Home Assistant outbound cloud bridge service.

PC-A (`ha-cloud-bridge.service`) initiates all connections OUTBOUND over HTTPS
to Kubotics-Backend:
1. Pushes HA overview snapshots (`POST /api/v1/ha/edge/snapshot`) on startup,
   every local state change, and periodic heartbeats.
2. Long-polls (`GET /api/v1/ha/edge/poll`) for commands issued from the Angular
   dashboard (`POST /api/v1/ha/act`), executes them locally against the bridged
   HA VM (`192.168.1.200:8123`), and returns outcomes via
   `POST /api/v1/ha/edge/result`.

Zero inbound connections are ever opened to PC-A or the HA VM.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import jwt
from jwt import PyJWKClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.tasks import DeviceSnapshotCache

logger = logging.getLogger(__name__)

DATASET_NAME = "home_assistant"
COMMAND_MAX_AGE_S = 15.0

ALLOWED_DOMAINS = (
    "light",
    "switch",
    "fan",
    "media_player",
    "vacuum",
    "climate",
    "scene",
    "script",
    "automation",
    "button",
)
ALLOWED_ACTIONS = ("on", "off", "toggle", "activate", "run", "press")


@dataclass
class PendingHaCommand:
    id: str
    entity_id: str
    action: str
    created_mono: float
    future: asyncio.Future[dict[str, Any]]
    dispatched: bool = False


class HaBridgeBroker:
    """In-memory command broker + latest snapshot cache for the HA cloud bridge."""

    def __init__(self) -> None:
        self._snapshot: dict[str, Any] | None = None
        self._updated_at: datetime | None = None
        self._pending: dict[str, PendingHaCommand] = {}
        self._wake_event: asyncio.Event | None = None

    def _event(self) -> asyncio.Event:
        if self._wake_event is None:
            self._wake_event = asyncio.Event()
        return self._wake_event

    def reset(self) -> None:
        """Reset broker state (used by unit tests)."""
        self._snapshot = None
        self._updated_at = None
        for cmd in list(self._pending.values()):
            if not cmd.future.done():
                cmd.future.cancel()
        self._pending.clear()
        self._wake_event = None

    def update_snapshot(
        self,
        overview: dict[str, Any],
        updated_at: datetime | None = None,
    ) -> datetime:
        ts = updated_at or datetime.now(UTC)
        self._snapshot = {
            "devices": list(overview.get("devices") or []),
            "scenes": list(overview.get("scenes") or []),
            "scripts": list(overview.get("scripts") or []),
            "automations": list(overview.get("automations") or []),
        }
        self._updated_at = ts
        return ts

    def get_fresh_snapshot(self, max_age_s: float | None = None) -> dict[str, Any] | None:
        if self._snapshot is None or self._updated_at is None:
            return None
        threshold = (
            settings.HA_BRIDGE_STALE_SECONDS if max_age_s is None else max_age_s
        )
        age = (datetime.now(UTC) - self._updated_at).total_seconds()
        if age > threshold:
            return None
        return self._snapshot

    def _prune_stale(self) -> None:
        now_m = time.monotonic()
        stale_ids = [
            cid
            for cid, cmd in self._pending.items()
            if (now_m - cmd.created_mono) > COMMAND_MAX_AGE_S or cmd.future.done()
        ]
        for cid in stale_ids:
            cmd = self._pending.pop(cid, None)
            if cmd and not cmd.future.done():
                cmd.future.set_result({"ok": False, "error": "HA command expired"})

    async def enqueue_and_wait(
        self,
        entity_id: str,
        action: str,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Queue one HA command, wake PC-A long-poll, and wait for execution."""
        validate_ha_command(entity_id, action)
        self._prune_stale()

        loop = asyncio.get_running_loop()
        cid = uuid.uuid4().hex
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        cmd = PendingHaCommand(
            id=cid,
            entity_id=entity_id,
            action=action,
            created_mono=time.monotonic(),
            future=fut,
        )
        self._pending[cid] = cmd
        self._event().set()

        wait_s = settings.HA_BRIDGE_ACT_TIMEOUT_S if timeout_s is None else timeout_s
        try:
            return await asyncio.wait_for(fut, timeout=wait_s)
        except TimeoutError:
            return {"ok": False, "error": "Home Assistant bridge timed out (PC-A offline)"}
        finally:
            self._pending.pop(cid, None)

    async def poll_commands(self, timeout_s: float | None = None) -> list[dict[str, str]]:
        """Wait up to timeout_s for undispatched commands and return them to PC-A."""
        wait_s = settings.HA_BRIDGE_POLL_TIMEOUT_S if timeout_s is None else timeout_s
        deadline = time.monotonic() + max(0.0, wait_s)

        while True:
            self._prune_stale()
            ready = [
                cmd for cmd in self._pending.values()
                if not cmd.dispatched and not cmd.future.done()
            ]
            if ready:
                out: list[dict[str, str]] = []
                for cmd in ready:
                    cmd.dispatched = True
                    out.append(
                        {
                            "id": cmd.id,
                            "entity_id": cmd.entity_id,
                            "action": cmd.action,
                        }
                    )
                self._event().clear()
                return out

            self._event().clear()
            # Re-check immediately after clear to avoid race with enqueue_and_wait
            if any(not c.dispatched and not c.future.done() for c in self._pending.values()):
                continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return []

            try:
                await asyncio.wait_for(self._event().wait(), timeout=remaining)
            except TimeoutError:
                return []

    def resolve_command(
        self,
        command_id: str,
        ok: bool,
        error: str | None = None,
        result: dict[str, Any] | None = None,
        overview: dict[str, Any] | None = None,
    ) -> bool:
        """Resolve a pending command future from PC-A's POST /edge/result."""
        if overview is not None:
            self.update_snapshot(overview)
        cmd = self._pending.pop(command_id, None)
        if cmd is None or cmd.future.done():
            return False
        payload: dict[str, Any] = {"ok": bool(ok)}
        if error:
            payload["error"] = str(error)[:200]
        if result is not None:
            payload["result"] = result
        cmd.future.set_result(payload)
        return True


broker = HaBridgeBroker()


def validate_ha_command(entity_id: str, action: str) -> None:
    """Validate entity_id domain and action before dispatching to PC-A."""
    eid = (entity_id or "").strip()
    act = (action or "").strip()
    if "." not in eid:
        raise ValueError("entity_id must be '<domain>.<object_id>'")
    domain, _, obj = eid.partition(".")
    if domain not in ALLOWED_DOMAINS or not obj:
        raise ValueError(f"unsupported Home Assistant domain: {domain!r}")
    if act not in ALLOWED_ACTIONS:
        raise ValueError(f"unsupported Home Assistant action: {act!r}")


# ---------------------------------------------------------------------------
# DB snapshot persistence (survives container restarts within staleness window)
# ---------------------------------------------------------------------------
async def save_snapshot_db(db: AsyncSession, overview: dict[str, Any], ts: datetime) -> None:
    result = await db.execute(
        select(DeviceSnapshotCache).where(DeviceSnapshotCache.dataset == DATASET_NAME)
    )
    cached = result.scalars().first()
    if cached is None:
        cached = DeviceSnapshotCache(
            dataset=DATASET_NAME,
            source="pc-a-ha-bridge",
            payload=overview,
            updated_at=ts,
        )
        db.add(cached)
    else:
        cached.source = "pc-a-ha-bridge"
        cached.payload = overview
        cached.updated_at = ts
    await db.commit()


async def load_fresh_snapshot(db: AsyncSession) -> dict[str, Any] | None:
    """Return fresh overview from memory first, falling back to DeviceSnapshotCache."""
    mem = broker.get_fresh_snapshot()
    if mem is not None:
        return mem

    result = await db.execute(
        select(DeviceSnapshotCache).where(DeviceSnapshotCache.dataset == DATASET_NAME)
    )
    cached = result.scalars().first()
    if cached is None or cached.updated_at is None or not isinstance(cached.payload, dict):
        return None

    ts = cached.updated_at
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    age = (datetime.now(UTC) - ts).total_seconds()
    if age > settings.HA_BRIDGE_STALE_SECONDS:
        return None

    broker.update_snapshot(cached.payload, updated_at=ts)
    return broker.get_fresh_snapshot()


# ---------------------------------------------------------------------------
# Microsoft Entra ID (MSAL ID token) verification — all tenant users allowed
# ---------------------------------------------------------------------------
_jwk_clients: dict[str, PyJWKClient] = {}


def _get_jwk_client(tenant_id: str) -> PyJWKClient:
    client = _jwk_clients.get(tenant_id)
    if client is None:
        jwks_url = f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys"
        client = PyJWKClient(jwks_url, cache_keys=True, lifespan=3600)
        _jwk_clients[tenant_id] = client
    return client


def verify_entra_jwt(token: str) -> dict[str, Any]:
    """Verify an Entra ID JWT (MSAL idToken) issued for our tenant and SPA client.

    Allows any authenticated user in the configured Entra tenant (Vincent 2026-11-28:
    '1. allow all users'). Raises ValueError on any invalid/expired/wrong-tenant token.
    """
    tenant_id = (settings.AZURE_TENANT_ID or settings.M365_TENANT_ID).strip()
    client_id = (settings.AZURE_CLIENT_ID or settings.M365_CLIENT_ID).strip()
    if not tenant_id or not client_id:
        raise ValueError("Entra ID tenant/client not configured on backend")

    try:
        jwk_client = _get_jwk_client(tenant_id)
        signing_key = jwk_client.get_signing_key_from_jwt(token)
        issuers = [
            f"https://login.microsoftonline.com/{tenant_id}/v2.0",
            f"https://sts.windows.net/{tenant_id}/",
        ]
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=[client_id, f"api://{client_id}"],
            issuer=issuers,
            options={"require": ["exp", "iss", "aud"]},
        )
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Invalid Entra token: {type(exc).__name__}") from exc

    tid = claims.get("tid")
    if tid and tid != tenant_id:
        raise ValueError("Token tenant mismatch")
    return claims
