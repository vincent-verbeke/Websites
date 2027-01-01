"""IBKR money-path journal — the ``binance_executor_orders`` half for IBKR.

Vincent 2027-01-01 ("Probably good to create the same for IBKR in the db"):
the Binance executor already persists every decision in
``binance_executor_state`` / ``binance_executor_orders``; this module writes
the IBKR equivalent, in the SAME ``crm`` schema:

  * ``ibkr_instructions`` — append-only journal of every
    ``create_order_instruction`` / ``delete_order_instruction`` attempt from
    whichever seam made it (``POST /api/v1/ibkr/instructions``, the generic
    ``POST /api/v1/ibkr/mcp/call`` proxy, or the cloud daily plan runner),
    with the args, the outcome and the MCP result.
  * ``ibkr_plan_runs`` — one row per cloud daily-plan run (dry AND live):
    day, mode, ok, capital, counts, the per-entry outcomes and the notes, so
    any run can be replayed without digging in the ``device_snapshot_cache``
    blob.

Plan STATE stays where it is (``device_snapshot_cache`` dataset
``ibkr_plan_state``): it is already in Postgres and the dev/cloud interop
import path writes that exact row — this journal never touches it.

Contracts:
  * ``record()`` is FAIL-SOFT. By the time it runs the instruction is already
    staged (or the run already happened): a DB blip may lose a journal row
    and logs one warning, it NEVER fails, retries or duplicates the operation
    it observes.
  * Rows are built AFTER the MCP outcome is known — the journal observes
    attempts, it never predicts them (no row for a call that never reached
    the network layer, except the explicit ``error`` outcomes the caller saw).
  * No token material: only args + the MCP tool result, the same data the
    endpoints already return to the admin caller.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ibkr import IbkrInstruction, IbkrPlanRun

logger = logging.getLogger(__name__)

CREATE_TOOL = "create_order_instruction"
DELETE_TOOL = "delete_order_instruction"


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def instruction_row(
    *,
    source: str,
    args: dict,
    status: str,
    instruction_id: str | None = None,
    detail: str = "",
    result: Any = None,
) -> IbkrInstruction:
    """One journal row from MCP create/delete args (never raises)."""
    a = args if isinstance(args, dict) else {}
    conid = a.get("contract_id_ex") or a.get("conid") or a.get("contract_id") or ""
    # delete flows carry the id in the args (``{"id": ...}``), create flows
    # return it in the tool result — fall back so neither loses the key.
    iid = instruction_id if instruction_id not in (None, "") else (
        a.get("id") or a.get("instruction_id") or None
    )
    return IbkrInstruction(
        source=str(source or "")[:200],
        conid=str(conid)[:24],
        symbol=str(a.get("symbol") or "")[:24],
        side=str(a.get("side") or "")[:8],
        quantity=_num(a.get("quantity")) or 0.0,
        limit_price=_num(a.get("limit_price")),
        currency=str(a.get("currency") or "")[:8],
        exchange=str(a.get("exchange") or "")[:24],
        status=str(status or "")[:32],
        instruction_id=(str(iid)[:64] if iid not in (None, "") else None),
        detail=str(detail or ""),
        result=result if isinstance(result, dict) else {},
    )


def run_row(
    *,
    day: str,
    mode: str,
    ok: bool,
    capital: float,
    result: dict,
) -> IbkrPlanRun:
    """One run row from the runner's result dict (never raises).

    Counts derive from the run's per-entry ``instructions`` list (the exact
    shape ``run_daily_plan`` returns): ``created`` / ``error`` are statuses,
    ``skipped`` absorbs everything else (``skipped`` + ``dry_run``).
    """
    res = result if isinstance(result, dict) else {}
    entries = res.get("instructions")
    entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    created = sum(1 for e in entries if e.get("status") == "created")
    errors = sum(1 for e in entries if e.get("status") == "error")
    return IbkrPlanRun(
        day=str(day or "")[:10],
        mode="dry" if str(mode or "").startswith("dry") else "live",
        ok=bool(ok),
        capital=_num(capital) or 0.0,
        created=created,
        skipped=max(len(entries) - created - errors, 0),
        errors=errors,
        whatsapp=bool(res.get("whatsapp")),
        notes=[str(n) for n in (res.get("notes") or [])][:200],
        instructions=entries,
    )


async def record(
    db: AsyncSession,
    run: IbkrPlanRun | None = None,
    instructions: Iterable[IbkrInstruction] = (),
) -> bool:
    """Commit the journal rows; NEVER raises (fail-soft, logs a warning).

    Returns True when the rows landed, False on any DB failure (after a
    best-effort rollback so the caller's session stays usable).
    """
    rows = [r for r in (instructions or []) if r is not None]
    if run is None and not rows:
        return True
    try:
        if run is not None:
            db.add(run)
        for row in rows:
            db.add(row)
        await db.commit()
        return True
    except Exception as e:  # noqa: BLE001 — journal must never fail the caller
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001, S110 — rollback is best-effort too
            pass
        logger.warning(
            "[ibkr-journal] write failed (%s) — run/instruction NOT journaled",
            type(e).__name__,
        )
        return False
