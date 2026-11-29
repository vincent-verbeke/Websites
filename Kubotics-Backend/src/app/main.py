import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.binance_executor import router as binance_executor_router
from app.api.v1.channel_adapters import router as channel_adapters_router
from app.api.v1.cloud_dashboard import router as cloud_dashboard_router
from app.api.v1.contact_email import legacy_mail_router
from app.api.v1.contact_email import router as contact_email_router
from app.api.v1.endpoints import router as api_v1_router
from app.api.v1.ha_bridge import router as ha_bridge_router
from app.api.v1.ibkr_mcp import router as ibkr_mcp_router
from app.api.v1.ibkr_plan import router as ibkr_plan_router
from app.api.v1.invoices import router as invoices_router
from app.api.v1.lead_followup import router as lead_followup_router
from app.api.v1.mail_agent import router as mail_agent_router
from app.api.v1.marketing_guard import router as marketing_guard_router
from app.api.v1.needle import router as needle_router
from app.api.v1.trading_watch import router as trading_watch_router
from app.api.whatsapp import router as whatsapp_router
from app.core.config import settings
from app.db.session import Base, engine
from app.services import binance_executor as binance_executor_service
from app.services import ibkr_mcp as ibkr_mcp_service
from app.services import ibkr_plan as ibkr_plan_service
from app.services import invoice_watch as invoice_watch_service
from app.services import lead_followup as lead_followup_service
from app.services import mail_agent as mail_agent_service
from app.services import needle_watchdog as needle_watchdog_service
from app.services import trading_watch as trading_watch_service

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing Kubotics Autonomous Platform API...")
    # Create missing tables idempotently in EVERY environment: prod runs
    # DEBUG=false and the repo ships no alembic migrations, so new models
    # (ScheduledTask/InboundEvent/DeviceSnapshotCache/AgentOutput) would never
    # exist in the RDS schema (500s on first use). create_all only creates
    # absent tables — it never alters or drops existing ones. Failures are
    # logged, not fatal (preserves the old DEBUG-gated resilience: the app
    # still boots and /health answers if the DB is briefly unreachable).
    # (Jcode hotfix 2026-11-01, prompt §8 — replace with alembic migrations.)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        logger.info("[DB] Ensured PostgreSQL tables (create_all, all envs).")
    except Exception as e:  # noqa: BLE001
        logger.warning("[DB] create_all skipped: %s", e)
    # B2/B3 additive columns (docs §16/§17): create_all never ALTERs existing
    # tables and the repo has no alembic yet (prompt §8) -> idempotent adds.
    try:
        from sqlalchemy import text as _sql_text
        _contact_cols = [
            "utm_source varchar(64)", "utm_medium varchar(64)",
            "utm_campaign varchar(128)", "utm_content varchar(128)",
            "utm_term varchar(128)", "gclid varchar(256)",
            "referrer_url text", "first_touch_at timestamptz",
            "last_touch_at timestamptz",
            "consent_status varchar(32) DEFAULT 'unknown'",
            "consent_source varchar(64)", "consent_at timestamptz",
            "suppressed boolean DEFAULT false", "suppression_reason varchar(255)",
        ]
        async with engine.begin() as conn:
            for _col in _contact_cols:
                await conn.execute(_sql_text(
                    f"ALTER TABLE contacts ADD COLUMN IF NOT EXISTS {_col}"))
        logger.info("[DB] contact attribution/consent columns ensured (B2/B3).")
    except Exception as e:  # noqa: BLE001
        logger.warning("[DB] contact column migration skipped: %s", e)
    # Cloud trading watcher (Vincent-authorized 2026-11-01 — docs/TRADING_WATCH_CLOUD.md)
    wt = None
    if settings.TRADING_WATCH_ENABLED:
        wt = asyncio.create_task(trading_watch_service.watch_loop())
        logger.info("[trading-watch] background loop started (interval=%ss, sms=%s)",
                    settings.TRADING_WATCH_INTERVAL_S,
                    settings.TRADING_WATCH_SMS_ENABLED)
    # Kubot mail agent (docs/KUBOT_MAIL_AGENT_PLAN.md) — OFF by default (Phase 0
    # contract); Phase B deploy flips MAIL_AGENT_ENABLED=true (Liz-only test).
    ma = None
    if settings.MAIL_AGENT_ENABLED:
        ma = asyncio.create_task(mail_agent_service.watch_loop())
        logger.info("[mail-agent] background loop started (interval=%ss, mode=%s, upn=%s)",
                    settings.MAIL_AGENT_POLL_INTERVAL_S,
                    settings.MAIL_AGENT_MODE,
                    mail_agent_service.resolve_upn())
    # IBKR MCP account feed (docs/IBKR_MCP_BACKEND.md, Vincent 2026-11-14) —
    # default OFF: maybe_start_poller() returns None unless IBKR_MCP_ENABLED
    # AND IBKR_MCP_REDIRECT_URI are set, so today's behavior stays untouched.
    ib = ibkr_mcp_service.maybe_start_poller()
    if ib is not None:
        logger.info("[ibkr-mcp] background poller started (interval=%ss)",
                    settings.IBKR_MCP_POLL_INTERVAL_S)
    # IBKR daily plan runner (docs/IBKR_MCP_BACKEND.md §10.7, Phase 2a) —
    # default OFF: maybe_start_plan_loop() returns None unless
    # IBKR_PLAN_DAILY_ENABLED is set, so today's behavior stays untouched.
    ip = ibkr_plan_service.maybe_start_plan_loop()
    if ip is not None:
        logger.info("[ibkr-plan] daily plan loop started (Mon-Fri 09:05-16:30 "
                    "Europe/Zurich)")
    # Lead follow-up state machine (docs/LEAD_FOLLOWUP_PLAN.md) — default OFF:
    # maybe_start_followup_loop() returns None unless LEAD_FOLLOWUP_ENABLED is
    # set, so today's behavior stays untouched (nothing drafted, nothing sent).
    lf = lead_followup_service.maybe_start_followup_loop()
    if lf is not None:
        logger.info("[lead-followup] background loop started (interval=%ss, "
                    "quiet=%s-%s, caps=%s/day x %s touches)",
                    lead_followup_service.CYCLE_TICK_S,
                    settings.LEAD_FOLLOWUP_QUIET_START,
                    settings.LEAD_FOLLOWUP_QUIET_END,
                    settings.LEAD_FOLLOWUP_MAX_PER_DAY,
                    settings.LEAD_FOLLOWUP_MAX_TOUCHES)
    # needle3 inbox watchdog (Vincent 2026-11-27) — alerts when operator
    # WhatsApp rows stall because needle3.service on PC-A is down. Alert-only,
    # never mutates queue state; runs in cloud so it works WHILE PC-A is off.
    nw = needle_watchdog_service.maybe_start_needle_watchdog_loop()
    if nw is not None:
        logger.info("[needle-watchdog] background loop started (tick=%ss, "
                    "stale=%ss, dispatched=%ss)",
                    settings.NEEDLE_WATCHDOG_TICK_S,
                    settings.NEEDLE_WATCHDOG_STALE_AFTER_S,
                    settings.NEEDLE_WATCHDOG_DISPATCHED_AFTER_S)
    # Binance Executor (Vincent GO 2026-11-28; docs/BINANCE_EXECUTOR.md) —
    # default OFF: maybe_start_* returns None unless BINANCE_EXECUTOR_ENABLED,
    # and even then orders are DRY unless BINANCE_EXECUTOR_DRY_RUN=false.
    be = binance_executor_service.maybe_start_binance_executor_loop()
    if be is not None:
        logger.info("[binance-executor] background loop started (carry=%ss, "
                    "momentum=%ss, dry_run=%s)",
                    settings.BINANCE_EXECUTOR_CARRY_TICK_S,
                    settings.BINANCE_EXECUTOR_MOMENTUM_TICK_S,
                    settings.BINANCE_EXECUTOR_DRY_RUN)
    # Daily invoice watch (docs/features/invoice-watch-daily.md) — default OFF:
    # maybe_start_invoice_loop() returns None unless INVOICE_WATCH_ENABLED is
    # set, so today's behavior stays untouched (nothing fetched, nothing filed).
    iv = invoice_watch_service.maybe_start_invoice_loop()
    if iv is not None:
        logger.info("[invoice-watch] daily loop started (run_at=%s %s, "
                    "dry_run=%s, upn=%s)",
                    settings.INVOICE_WATCH_RUN_AT,
                    settings.INVOICE_WATCH_TZ,
                    settings.INVOICE_WATCH_DRY_RUN,
                    invoice_watch_service.resolve_upn())
    yield
    if iv is not None:
        iv.cancel()
        with suppress(asyncio.CancelledError):
            await iv
    if be is not None:
        be.cancel()
        with suppress(asyncio.CancelledError):
            await be
    if nw is not None:
        nw.cancel()
        with suppress(asyncio.CancelledError):
            await nw
    if lf is not None:
        lf.cancel()
        with suppress(asyncio.CancelledError):
            await lf
    if ip is not None:
        ip.cancel()
        with suppress(asyncio.CancelledError):
            await ip
    if ib is not None:
        ib.cancel()
        with suppress(asyncio.CancelledError):
            await ib
    if ma is not None:
        ma.cancel()
        with suppress(asyncio.CancelledError):
            await ma
    if wt is not None:
        wt.cancel()
        with suppress(asyncio.CancelledError):
            await wt
    logger.info("Shutting down Kubotics API...")
    await engine.dispose()


app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    docs_url=f"{settings.API_V1_STR}/docs",
    redoc_url=f"{settings.API_V1_STR}/redoc",
    lifespan=lifespan,
)

# CORS setup for frontend (kubotics.ch and local testing)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Health check route for AWS Application Load Balancer (ALB)
@app.get("/health", tags=["Health"])
async def health_check():
    return {
        "status": "healthy",
        "service": "kubotics-backend",
        "version": settings.VERSION,
        "environment": settings.ENVIRONMENT,
    }


# Include API V1 Router
app.include_router(api_v1_router, prefix=settings.API_V1_STR)
app.include_router(contact_email_router, prefix=settings.API_V1_STR)
app.include_router(legacy_mail_router, prefix="/mail")
app.include_router(channel_adapters_router, prefix=settings.API_V1_STR)
app.include_router(cloud_dashboard_router, prefix=settings.API_V1_STR)
# trading watcher control/status (/api/v1/trading/watch/{test,status})
app.include_router(trading_watch_router, prefix=settings.API_V1_STR)
# Binance Executor (/api/v1/binance/executor/{status,run,stop})
app.include_router(binance_executor_router, prefix=settings.API_V1_STR)
# spend caps + campaign metrics (B4/B5: /api/v1/spend/*, /api/v1/campaigns/*)
app.include_router(marketing_guard_router, prefix=settings.API_V1_STR)

# needle3 orchestrator intake (/api/v1/needle/inbox, /ack, /inject)
app.include_router(needle_router, prefix=f"{settings.API_V1_STR}/needle")

# Kubot mail agent admin (/api/v1/mail/status, /senders, /messages, /poll)
app.include_router(mail_agent_router, prefix=settings.API_V1_STR)

# IBKR MCP auth + control (/api/v1/ibkr/auth/*, /api/v1/ibkr/mcp/refresh) —
# inert (503 "not configured") unless IBKR_MCP_ENABLED + IBKR_MCP_REDIRECT_URI.
app.include_router(ibkr_mcp_router, prefix=settings.API_V1_STR)

# IBKR daily plan runner (Phase 2a, docs/IBKR_MCP_BACKEND.md §10.7):
# /api/v1/ibkr/plan/state[/import] (admin) + /api/v1/ibkr/plan/dry-run (admin,
# feed-gated). The scheduler itself is gated by IBKR_PLAN_DAILY_ENABLED (off).
app.include_router(ibkr_plan_router, prefix=settings.API_V1_STR)

# Lead follow-up admin (/api/v1/leads/followup/status + /{contact_id}/stop) —
# the SCHEDULER itself is gated by LEAD_FOLLOWUP_ENABLED (off by default).
app.include_router(lead_followup_router, prefix=settings.API_V1_STR)

# Invoice watch admin (/api/v1/invoices/status, /run) — the daily LOOP itself
# is gated by INVOICE_WATCH_ENABLED (off by default); /run is the manual
# first-test trigger (docs/features/invoice-watch-daily.md).
app.include_router(invoices_router, prefix=settings.API_V1_STR)

# Home Assistant outbound cloud bridge (/api/v1/ha/* and /api/ha/* compat)
app.include_router(ha_bridge_router, prefix=settings.API_V1_STR)
app.include_router(ha_bridge_router, prefix="/api")

# WhatsApp Webhook Routers (Mounted both at root and /api/whatsapp for full backwards-compatibility)
app.include_router(whatsapp_router, prefix="/api/whatsapp")
app.include_router(whatsapp_router, prefix=f"{settings.API_V1_STR}/whatsapp")
