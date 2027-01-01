"""IBKR MCP connector models: OAuth token store + transient PKCE states.

Stability rules (docs/IBKR_MCP_BACKEND.md):
  * ``ibkr_mcp_tokens`` holds exactly ONE row (id='singleton') — access/refresh
    tokens for the official IBKR MCP connector. Values are never logged,
    never returned by any endpoint, never committed anywhere on purpose.
  * ``ibkr_mcp_auth_states`` holds server-side PKCE verifier+state rows for the
    online (phone) re-auth flow: single use, TTL enforced by the service.
"""
from __future__ import annotations

from sqlalchemy import JSON, Boolean, Column, DateTime, Float, Integer, String, Text, func

from app.db.session import Base

TOKEN_ROW_ID = "singleton"


class IbkrMcpToken(Base):
    """Singleton IBKR MCP OAuth token row (rotating refresh-token safe)."""

    __tablename__ = "ibkr_mcp_tokens"

    id = Column(String(32), primary_key=True, default=TOKEN_ROW_ID)
    access_token = Column(Text, nullable=False)
    # Single-use (rotating) refresh token — 2026-11-13 family revocation means
    # exactly one serialized refresher may ever rotate this value.
    refresh_token = Column(Text, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    scope = Column(String(512), nullable=True)
    token_type = Column(String(32), default="Bearer", nullable=False)
    # Last token issuance (connect or refresh) — surfaced by GET /ibkr/auth/status.
    last_refresh_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class IbkrMcpAuthState(Base):
    """One pending online re-auth (PKCE verifier + OAuth state), single use."""

    __tablename__ = "ibkr_mcp_auth_states"

    state = Column(String(64), primary_key=True)
    verifier = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # Set the moment the state is consumed by /auth/callback (single use).
    consumed_at = Column(DateTime(timezone=True), nullable=True)


class IbkrInstruction(Base):
    """Append-only journal of every staged/removed review instruction.

    The Binance executor keeps its money path in ``binance_executor_orders``
    (Vincent GO 2026-11-28); this is the IBKR half of that pattern
    (Vincent 2027-01-01, "create the same for IBKR in the db").

    One row per ``create_order_instruction`` / ``delete_order_instruction``
    attempt, from whichever seam made it (``POST /api/v1/ibkr/instructions``,
    the ``POST /api/v1/ibkr/mcp/call`` proxy, or the cloud daily plan), with
    the args, the outcome (``created`` | ``deleted`` | ``skipped_duplicate`` |
    ``error``) and the MCP result. NEVER written before the MCP call: the
    journal observes attempts, it does not predict them. Append-only — the
    lifecycle lives in the ``status`` column, rows are never rewritten.
    """

    __tablename__ = "ibkr_instructions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    source = Column(String(200), nullable=False, default="", server_default="")
    conid = Column(String(24), nullable=False, default="", server_default="")
    symbol = Column(String(24), nullable=False, default="", server_default="")
    side = Column(String(8), nullable=False, default="", server_default="")
    quantity = Column(Float, nullable=False, default=0.0, server_default="0")
    limit_price = Column(Float, nullable=True)
    currency = Column(String(8), nullable=False, default="", server_default="")
    exchange = Column(String(24), nullable=False, default="", server_default="")
    status = Column(String(32), nullable=False, default="created",
                    server_default="created")
    instruction_id = Column(String(64), nullable=True)
    detail = Column(Text, nullable=False, default="", server_default="")
    result = Column(JSON, nullable=False, default=dict, server_default="{}")


class IbkrPlanRun(Base):
    """One row per cloud daily-plan run (dry AND live) — replay without the
    ``device_snapshot_cache`` blob: day, mode, ok, capital, the per-entry
    outcomes and the run notes. The plan STATE itself stays in the
    ``ibkr_plan_state`` cache row (already Postgres; the dev/cloud interop
    import writes that exact row)."""

    __tablename__ = "ibkr_plan_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    day = Column(String(10), nullable=False, server_default="")  # YYYY-MM-DD (Zurich)
    mode = Column(String(4), nullable=False, default="live", server_default="live")
    ok = Column(Boolean, nullable=False, default=False, server_default="false")
    capital = Column(Float, nullable=False, default=0.0, server_default="0")
    created = Column(Integer, nullable=False, default=0, server_default="0")
    skipped = Column(Integer, nullable=False, default=0, server_default="0")
    errors = Column(Integer, nullable=False, default=0, server_default="0")
    whatsapp = Column(Boolean, nullable=False, default=False, server_default="false")
    notes = Column(JSON, nullable=False, default=list, server_default="[]")
    instructions = Column(JSON, nullable=False, default=list, server_default="[]")
