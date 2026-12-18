#!/usr/bin/env python3
"""ibkr_spread — the 50/50 limit rule (Vincent 2026-11-11):

  "implement and review spread between last executed price and the first
   order 50/50 and let's do limit order based on that"

A BUY limit is priced HALFWAY (50/50) across the spread between

  * the LAST executed price (the last trade), and
  * the FIRST order in the book = the best ask, i.e. the first sell order a
    BUY would hit —

    limit = last + 0.5 * (ask - last)            # 50% of that spread

Guards (never over the target, never cross the book, C3 = deterministic):
  * no usable last -> 0.0, the caller skips the sleeve (as before);
  * no top-of-book (`bid-ask` missing or {}) -> LIMIT at last, the rule that
    stood before this ask (SIX lines SWDA/EIMI/GOVB returned no book when
    probed 2026-11-11, so the fallback is a real everyday case);
  * the limit is capped AT the ask: a buy limit at/above the first order
    would cross the book and fill there — never intended;
  * the limit is capped at +MAX_ABOVE over the freshest market reference
    (the lower of the gate last and the snapshot last) — Vincent 2026-11-30
    "IBKR limit order is 3% higher than market value … ensure that we don't
    make such exaggerated orders": before this the ONLY ceiling was the ask,
    so a wide/mis-printed book or a snapshot inside the 5% listing
    tolerance could price a BUY 3-5% over the market price he reviews;
  * SNAP_TOL (5%): a snapshot `last` further than that off the trusted gate
    last is a different listing/currency (one conid can trade on SIX/LSE/
    Xetra) -> the snapshot is ignored so it can never resize a CHF target.

Pure functions only: no MCP calls, no network, no orders. The callers are
daily_invest.mcp_review_place (every sleeve) and
ibkr_watch_static.queue_small (the SMALL review-queue instruction).
"""
from __future__ import annotations

import math

SNAP_TOL = 0.05        # |snap_last / gate_last - 1| above = another line

# Vincent 2026-11-30 ("the limit order is 3% higher than market value —
# don't make such exaggerated orders"): a BUY limit may sit at most +1% over
# the freshest market reference we trust, where the reference is the LOWER
# of the (live, Yahoo) gate last and the (IBKR) snapshot last — so the order
# can never be over-priced against either number he compares with. The ask
# stays the absolute ceiling on top of this (never cross the book).
MAX_ABOVE = 0.01

# IBKR minimum price variation ("tick") per conid. Two rejections from
# IBKR itself:
#   * VGSA/SMALL (912229874) 4.2572 -> "price does not match min variation
#     of 0.0005" (Vincent 2026-11-30);
#   * CSBGC7/GOVB (32412936) 73.145 -> "does not meet variation
#     requirements" (Vincent 2026-12-18). Its whole price history sits on a
#     0.002 grid: 3y of SIX daily closes (751) plus H/L/O (2253) contain
#     404 three-decimal prices and ZERO odd thousandths, never a 4th
#     decimal — so the 50/50 midpoint 73.145 was off-grid by one unit.
# The remaining sleeves are read off their own 1y Yahoo daily closes (the
# grid that accepts every observed price, so a floor can never land off the
# venue's grid):
#   SWDA/IWDC/CHSPI 2dp only                    -> 0.01
#   EIMI/VAGX       odd thousandths present     -> 0.001
#   CORC/CORPB      odd ten-thousandths present -> 0.0001
# A BUY limit is FLOORED to the grid — never up (never over the target,
# never crosses the ask). Conids not listed keep the historical
# round(..., 4).
TICK_BY_CONID = {"912229874": 0.0005,   # SMALL / VGSA.DE (IBKR rejection)
                 "32412936": 0.002,     # GOVB / CSBGC7.SW (IBKR rejection)
                 "78999785": 0.01,      # SWDA.SW
                 "118059437": 0.01,     # IWDC.SW
                 "150029461": 0.01,     # CHSPI.SW
                 "153454131": 0.001,    # EIMI.SW
                 "514454916": 0.001,    # VAGX.SW
                 "370359661": 0.0001}   # CORPB / CORC.SW


def snap_tick(limit, conid):
    """`limit` floored to the contract's min price variation, or unchanged
    when the conid's tick is unknown (or limit is unusable)."""
    tick = TICK_BY_CONID.get(str(conid))
    if not tick or not limit or limit <= 0:
        return limit
    return round(math.floor(limit / tick + 1e-9) * tick, 4)


def _num(v):
    """Positive float or None (nulls, repeat-trade prices, junk)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def snap_last_ask(res):
    """get_price_snapshot result -> (last executed, first order/best ask).

    Response keys are hyphenated (MCP note: `bid_ask` -> `bid-ask`) and any
    part may be missing: `last.price` can be null (repeat trade at the same
    price), `bid-ask` comes back {} without a top-of-book feed. Never
    raises — (None, None) simply means "no data"."""
    if not isinstance(res, dict):
        return None, None
    lraw = res.get("last")
    last = _num(lraw.get("price")) if isinstance(lraw, dict) else _num(lraw)
    ba = res.get("bid-ask")
    ask = _num(ba.get("ask")) if isinstance(ba, dict) else None
    return last, ask


def spread_limit(last, ask):
    """The 50/50 rule itself -> (limit, rule label). See the docstring."""
    last = _num(last)
    if not last:
        return 0.0, "no live last"
    ask = _num(ask)
    if not ask:
        return round(last, 4), "at last (no top-of-book)"
    limit = min(round(last + 0.5 * (ask - last), 4), ask)   # midpoint, capped
    if limit <= 0:
        return 0.0, "no live last"
    return limit, f"50/50 last {last:g} / ask {ask:g}"


def _capped(limit, ref, rule):
    """Hard ceiling: never more than MAX_ABOVE over the market reference.

    `ref` is the freshest price we validated for this instruction (the lower
    of the gate last and the trusted snapshot last — see MAX_ABOVE). Only
    ever LOWERS the limit (a BUY below market just rests), so it composes
    with the ask cap and with snap_tick's floor-to-tick.
    """
    if not limit or limit <= 0 or not ref or ref <= 0:
        return limit, rule
    cap = round(ref * (1.0 + MAX_ABOVE), 4)
    if limit > cap:
        return cap, f"{rule} — capped +1% (market {ref:g})"
    return limit, rule


def trusted_last(gate_last, snap_last):
    """The snapshot last when it is clearly the same listing/currency as the
    trusted gate (Yahoo) last, else None."""
    g, s = _num(gate_last), _num(snap_last)
    if g and s and abs(s / g - 1.0) <= SNAP_TOL:
        return s
    return None


def limit_from(gate_last, snap, snap_note=""):
    """gate last + get_price_snapshot result -> (limit, rule label).

    `gate_last` is the already-validated Yahoo gate price (never 0 here),
    `snap` the raw snapshot result (None/{} = no read), `snap_note` why the
    snapshot batch itself failed — rendered into the label so the WhatsApp
    line always says which pricing basis an instruction used."""
    gate = _num(gate_last)
    if not gate:
        return 0.0, "no live last"
    if not isinstance(snap, dict) or not snap:
        note = (f"at last ({snap_note})" if snap_note
                else "at last (no snapshot)")
        return _capped(round(gate, 4), gate, note)
    s_last, s_ask = snap_last_ask(snap)
    last = trusted_last(gate, s_last)                 # snapshot last wins
    if last is not None:
        lim, rule = spread_limit(last, s_ask)
        return _capped(lim, min(gate, last), rule)   # never over EITHER price
    if s_ask and abs(s_ask / gate - 1.0) <= SNAP_TOL:
        lim, rule = spread_limit(gate, s_ask)     # ask verifiable -> use it
        return _capped(lim, gate, rule)
    if s_last:                                        # present, but off-market
        return _capped(round(gate, 4), gate,
                       "at last (snapshot last off-market)")
    return _capped(round(gate, 4), gate, "at last (no last in snapshot)")
