"""Home Assistant Cloud Bridge API (`/api/v1/ha/*` + `/api/ha/*` compat).

Two surfaces:
1. Dashboard SPA (`/ha/overview`, `/ha/act`):
   Requires an authenticated Microsoft Entra ID user in the tenant (`Authorization: Bearer <idToken>`)
   or the machine/admin token (`X-Needle-Token` / `NEEDLE_TOKEN`).
2. PC-A Outbound Bridge (`/ha/edge/snapshot`, `/ha/edge/poll`, `/ha/edge/result`):
   Requires `X-Needle-Token` (or `Authorization: Bearer <NEEDLE_TOKEN>`).
   Zero inbound ports on PC-A or the HA VM.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.cloud_dashboard import require_needle_bearer_token
from app.core.config import settings
from app.db.session import get_db
from app.services import ha_cloud_bridge

router = APIRouter(prefix="/ha", tags=["home-assistant"])


def require_ha_dashboard_user(
    authorization: str | None = Header(None),
    x_needle_token: str | None = Header(None, alias="X-Needle-Token"),
) -> dict[str, Any]:
    """Allow any signed-in Entra ID user in the tenant (or internal machine token)."""
    machine_secret = settings.NEEDLE_TOKEN or settings.API_SECRET_KEY
    if x_needle_token and machine_secret and x_needle_token.strip() == machine_secret:
        return {"sub": "machine", "preferred_username": "needle"}

    if authorization and authorization.startswith("Bearer "):
        raw_token = authorization.split("Bearer ", 1)[1].strip()
        if machine_secret and raw_token == machine_secret:
            return {"sub": "machine", "preferred_username": "bearer-machine"}
        try:
            return ha_cloud_bridge.verify_entra_jwt(raw_token)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(exc),
            ) from None

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Microsoft 365 sign-in Bearer token required",
    )


class HaActRequest(BaseModel):
    entity_id: str = Field(min_length=3, max_length=128)
    action: str = Field(default="toggle", min_length=2, max_length=32)


class HaEdgeSnapshotPayload(BaseModel):
    devices: list[dict[str, Any]] = Field(default_factory=list)
    scenes: list[dict[str, Any]] = Field(default_factory=list)
    scripts: list[dict[str, Any]] = Field(default_factory=list)
    automations: list[dict[str, Any]] = Field(default_factory=list)


class HaEdgeResultPayload(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    ok: bool
    error: str | None = None
    result: dict[str, Any] | None = None
    overview: HaEdgeSnapshotPayload | None = None


# ---------------------------------------------------------------------------
# SPA Dashboard Endpoints
# ---------------------------------------------------------------------------
@router.get("/overview")
async def get_ha_overview(
    _user: Annotated[dict[str, Any], Depends(require_ha_dashboard_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """Return latest HA entity overview pushed by PC-A; 502 when stale/offline."""
    snap = await ha_cloud_bridge.load_fresh_snapshot(db)
    if snap is None:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Home Assistant bridge offline or stale",
        )
    return snap


@router.post("/act")
async def post_ha_act(
    payload: HaActRequest,
    _user: Annotated[dict[str, Any], Depends(require_ha_dashboard_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """Dispatch a single HA action to PC-A over the outbound long-poll channel."""
    try:
        ha_cloud_bridge.validate_ha_command(payload.entity_id, payload.action)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None

    snap = await ha_cloud_bridge.load_fresh_snapshot(db)
    if snap is None:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Home Assistant bridge offline",
        )

    outcome = await ha_cloud_bridge.broker.enqueue_and_wait(
        entity_id=payload.entity_id.strip(),
        action=payload.action.strip(),
    )
    if not outcome.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=outcome.get("error") or "Home Assistant call failed",
        )
    return outcome


# ---------------------------------------------------------------------------
# PC-A Outbound Bridge Endpoints (Zero Inbound Connections to LAN)
# ---------------------------------------------------------------------------
@router.post("/edge/snapshot", dependencies=[Depends(require_needle_bearer_token)])
async def ingest_ha_snapshot(
    payload: HaEdgeSnapshotPayload,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """PC-A pushes HA entity overview (devices, scenes, scripts, automations)."""
    raw = payload.model_dump()
    ts = ha_cloud_bridge.broker.update_snapshot(raw)
    await ha_cloud_bridge.save_snapshot_db(db, raw, ts)
    return {"ok": True, "updated_at": ts.isoformat()}


@router.get("/edge/poll", dependencies=[Depends(require_needle_bearer_token)])
async def poll_ha_commands(
    timeout: float = Query(default=20.0, ge=0.0, le=25.0),
) -> dict[str, Any]:
    """PC-A holds an outbound HTTPS long-poll (<25s, safe under CloudFront 30s timeout)."""
    commands = await ha_cloud_bridge.broker.poll_commands(timeout_s=timeout)
    return {"commands": commands}


@router.post("/edge/result", dependencies=[Depends(require_needle_bearer_token)])
async def report_ha_result(
    payload: HaEdgeResultPayload,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """PC-A posts command outcome (and optional refreshed overview snapshot)."""
    ov_dict = payload.overview.model_dump() if payload.overview is not None else None
    matched = ha_cloud_bridge.broker.resolve_command(
        command_id=payload.id,
        ok=payload.ok,
        error=payload.error,
        result=payload.result,
        overview=ov_dict,
    )
    if ov_dict is not None:
        ts = ha_cloud_bridge.broker.update_snapshot(ov_dict)
        await ha_cloud_bridge.save_snapshot_db(db, ov_dict, ts)
    return {"ok": True, "matched": matched}
