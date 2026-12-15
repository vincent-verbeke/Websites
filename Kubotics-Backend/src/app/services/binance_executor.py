"""Binance Executor — the "Beat the Market" challenge stack, ported to the
cloud backend (Vincent GO 2026-11-28: *"pls call it Binance Executor from
now on … ensure we do live trading, not paper trading and port it to the
backend … follow-up each 4 hours the first 3 days"*).

Faithful port of two frozen programs (semantics, sizing and rails are the
challenge contract — never widened):

* **Carry (CORE)** — `jcode_strategy/carry_executor.py`: delta-neutral
  funding carry on up to ``CARRY_TOP_N`` liquid pairs. Spot leg FIRST and it
  must fill; the perp SHORT is only ever sent against an already-bought spot
  hedge (never naked); exit after ``FUNDING_EXIT_STREAK`` consecutive
  non-positive funding intervals; per-pair notional =
  ``budget * alloc_pct / top_n`` (4000 * 0.50 / 10 = 200 USD).
* **Momentum (SATELLITE)** — `xsec_live_deploy` / `xsec_rotate`: rank the
  Binance USDT/USDC perpetual universe by formation momentum over the latest
  60 x 4h closes, hold the top-N as PM perp LONG legs at a fixed small
  notional per pair (12.5 USD, the 2026-10-25 rotate precedent), close legs
  that fall out of the top-N.

**Rails (Vincent's, applied on every cycle):** env kill-switch
``BINANCE_EXECUTOR_STOP`` + DB key ``stop``; daily loss stop
(``DAILY_STOP_PCT`` of budget); drawdown halt (``DRAWDOWN_HALT_PCT``);
per-pair caps; hedge mode with explicit ``positionSide``; quantities floored
to the exchange step (never over). Dry-run is the code default — live is a
configuration decision (``BINANCE_EXECUTOR_DRY_RUN=false``) recorded here.

State lives in ``binance_executor_state`` (kv JSON) and every decision in
``binance_executor_orders``. Each live tick first **re-derives holdings from
the exchange** so a crash can never double-enter: the book, not our memory,
is authoritative.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.binance_executor import BinExecOrder, BinExecState

logger = logging.getLogger(__name__)

SPOT_HOST = "https://api.binance.com"
PAPI_HOST = "https://papi.binance.com"
FAPI_HOST = "https://fapi.binance.com"

# --- carry candidate universe (challenge: LIQUID_OK x spot map) -------------
CARRY_SPOT_MAP: dict[str, str] = {
    "SFPUSDT": "SFPUSDT", "DYDXUSDT": "DYDXUSDT", "CHRUSDT": "CHRUSDT",
    "UNIUSDC": "UNIUSDT", "UNIUSDT": "UNIUSDT", "PEOPLEUSDT": "PEOPLEUSDT",
    "LINKUSDC": "LINKUSDT", "LTCUSDC": "LTCUSDT", "SSVUSDT": "SSVUSDT",
    "NEARUSDC": "NEARUSDT", "ARBUSDC": "ARBUSDT", "VETUSDT": "VETUSDT",
    "JOEUSDT": "JOEUSDT",
    # bare SHIB spot leg (107.48M SHIB ~= $333, unhedged since forever)
    # adopted 2026-12-15 — Binance lists NO plain SHIB perp, only
    # 1000SHIBUSDT (1 contract unit = 1000 SHIB) -> see _perp_mult().
    "1000SHIBUSDT": "SHIBUSDT",
}

BARS_FORM = 60 * 4          # 60 x 4h bars of formation momentum (xsec)
MIN_COVERAGE = 0.9
KLINE_LIMIT = 360


# ---------------------------------------------------------------- utilities --
def _keys() -> tuple[str, str]:
    return settings.BINANCE_API_KEY, settings.BINANCE_API_SECRET


def _spot_asset(spot_sym: str) -> str:
    """Balance key for a spot trading symbol: live_book() keys spot balances
    by ASSET ('LINK'), while CARRY_SPOT_MAP values are spot symbols
    ('LINKUSDT'). Without this, every balance lookup silently missed."""
    for quote in ("USDT", "USDC", "BUSD", "FDUSD"):
        if spot_sym.endswith(quote):
            return spot_sym[:-len(quote)]
    return spot_sym


def _perp_mult(perp: str, spot_sym: str) -> float:
    """Perp CONTRACT UNITS per spot unit (1.0 for every 1:1 pair).

    Binance's 1000-prefixed contracts (1000SHIBUSDT = 1000 SHIB per unit)
    break the qty==qty assumption every carry leg was written with: without
    this, hedging the bare SHIB spot leg would size a 107,477,979-unit
    short ($333k, 1000x oversized) instead of 107,477 units ($333).
    """
    asset = _spot_asset(spot_sym)
    base = perp[:-4] if perp.endswith(("USDT", "USDC")) else perp
    m = re.match(r"^10+(.+)$", base)
    if m and m.group(1) == asset:
        return float(int(base[:len(base) - len(m.group(1))]))
    return 1.0


def _fmt_qty(qty: float, step: float) -> str:
    """Quantize to step WITHOUT stripping integer zeros (challenge bugfix:
    rstrip('0') turned '100.00000000' into '1')."""
    q = float(int(qty / step) * step) if step > 0 else qty
    s = f"{q:.8f}"
    intpart, frac = s.split(".")
    frac = frac.rstrip("0")
    return intpart if not frac else intpart + "." + frac


def _sign(params: dict, secret: str) -> str:
    qs = urllib.parse.urlencode(params)
    return hmac.new(secret.encode(), qs.encode(), hashlib.sha256).hexdigest()


def _request(method: str, url: str, api_key: str = "",
             body: bytes | None = None, timeout: int = 20
             ) -> tuple[int, dict]:
    """Synchronous signed/public HTTP. Called from async code via
    ``asyncio.to_thread`` (keeps the port close to the frozen originals)."""
    req = urllib.request.Request(
        url, data=body, method=method,
        headers={"X-MBX-APIKEY": api_key} if api_key else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            return r.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return e.code, {"raw": "non-json-error"}
    except Exception as e:  # noqa: BLE001
        return 0, {"error": str(e)}


def _signed_url(host: str, path: str, params: dict, post: bool,
                key: str, secret: str) -> tuple[str, bytes | None]:
    p = dict(params)
    p["timestamp"] = int(time.time() * 1000)
    p["recvWindow"] = 5000
    qs = urllib.parse.urlencode(p) + "&signature=" + _sign(p, secret)
    return f"{host}{path}?{qs}", (b"" if post else None)


async def _public(path: str, params: dict | None = None,
                  host: str = FAPI_HOST) -> tuple[int, dict]:
    url = host + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return await asyncio.to_thread(_request, "GET", url)


async def _signed(path: str, params: dict | None = None, *, post: bool = False,
                  host: str = PAPI_HOST) -> tuple[int, dict]:
    key, secret = _keys()
    url, body = await asyncio.to_thread(
        _signed_url, host, path, dict(params or {}), post, key, secret)
    return await asyncio.to_thread(_request, "POST" if post else "GET",
                                   url, key, body)


# ------------------------------------------------------------------- state ---
async def load_state(key: str, default: dict | None = None) -> dict:
    async with AsyncSessionLocal() as db:
        row = await db.get(BinExecState, key)
        return dict(row.value) if row and row.value else dict(default or {})


async def save_state(key: str, value: dict) -> None:
    async with AsyncSessionLocal() as db:
        row = await db.get(BinExecState, key)
        if row:
            row.value = value
        else:
            db.add(BinExecState(key=key, value=value))
        await db.commit()


async def journal(kind: str, *, symbol: str = "", side: str = "",
                  qty: float = 0.0, price: float = 0.0,
                  notional: float = 0.0, mode: str = "dry",
                  cycle: str = "", result: dict | None = None,
                  note: str = "") -> None:
    async with AsyncSessionLocal() as db:
        db.add(BinExecOrder(kind=kind, symbol=symbol, side=side, qty=qty,
                            price=price, notional=notional, mode=mode,
                            cycle=cycle, result=result or {}, note=note))
        await db.commit()


# ------------------------------------------------------------------- rails ---
async def rails_ok() -> tuple[bool, str]:
    """Vincent's kill/daily/drawdown rails — checked BEFORE any decision."""
    if settings.BINANCE_EXECUTOR_STOP:
        return False, "env BINANCE_EXECUTOR_STOP"
    st = await load_state("carry")
    if st.get("stop"):
        return False, "db state stop flag"
    budget = settings.BINANCE_EXECUTOR_CARRY_BUDGET_USD
    realized = float(st.get("realized", 0.0))
    if budget + realized < budget * (1 - settings.BINANCE_EXECUTOR_DRAWDOWN_HALT_PCT):
        return False, "drawdown halt"
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    if st.get("day") != day:
        st["day"] = day
        st["day_pnl"] = 0.0
        await save_state("carry", st)
    daily_stop = budget * settings.BINANCE_EXECUTOR_DAILY_STOP_PCT
    if float(st.get("day_pnl", 0.0)) <= -daily_stop:
        return False, "daily stop"
    return True, "ok"


# ------------------------------------------------------------ live holdings --
async def live_book() -> dict:
    """Authoritative holdings: perp positions (PM) + spot balances.

    **Fails loud on any signed-read error** (empty dict defaults removed):
    an unreachable account must never look like "nothing held" — that would
    re-enter a live book. Caught in dry-run E2E 2026-11-28 09:45.
    """
    code, um = await _signed("/papi/v1/um/account")
    if code != 200:
        raise RuntimeError(
            f"Binance papi /um/account failed (code={code}): {str(um)[:180]}"
            " — refusing to trade against an unknown book")
    positions: dict[str, dict] = {}
    for p in um.get("positions", []):
        amt = float(p.get("positionAmt") or 0)
        if amt:
            positions[p["symbol"]] = {
                "amt": amt, "entry": float(p.get("entryPrice") or 0),
                "side": p.get("positionSide") or
                        ("LONG" if amt > 0 else "SHORT"),
                "upnl": float(p.get("unrealizedProfit") or 0),
            }
    code, acc = await _signed("/api/v3/account", host=SPOT_HOST)
    if code != 200:
        raise RuntimeError(
            f"Binance spot /account failed (code={code}): {str(acc)[:180]}")
    spot = {b["asset"]: float(b["free"]) + float(b["locked"])
            for b in acc.get("balances", [])
            if float(b.get("free") or 0) or float(b.get("locked") or 0)}
    code, pm = await _signed("/papi/v1/account")
    if code != 200:
        raise RuntimeError(
            f"Binance papi /account failed (code={code}): {str(pm)[:180]}")
    equity = float(pm.get("accountEquity") or 0)
    available = float(pm.get("totalAvailableBalance") or 0)
    return {"positions": positions, "spot": spot,
            "equity": equity, "available": available}


_FILTER_CACHE: dict = {"ts": 0.0, "spot": None, "perp": None,
                       "perp_min": None}


async def _filter_maps() -> tuple[dict, dict, dict]:
    """Spot LOT_SIZE + perp LOT_SIZE/MIN_NOTIONAL maps, memoized 10 min.

    FULL exchangeInfo fetches (no ``symbols`` query — spot requires a JSON
    array there; the old plain-comma value returned -1100 and silently
    produced empty steps → 1e-8 fallback → live -1013 LOT_SIZE rejects on
    2026-11-28 08:57). First-fetch failure RAISES: an unknown step must
    never be defaulted.
    """
    now = time.time()
    if (_FILTER_CACHE["spot"] is not None
            and now - _FILTER_CACHE["ts"] < 600):
        return (_FILTER_CACHE["spot"], _FILTER_CACHE["perp"] or {},
                _FILTER_CACHE["perp_min"] or {})
    code, ex = await _public("/api/v3/exchangeInfo", host=SPOT_HOST)
    if code == 200 and ex.get("symbols"):
        _FILTER_CACHE["spot"] = {
            s["symbol"]: float(f["stepSize"])
            for s in ex["symbols"]
            for f in s.get("filters", [])
            if f.get("filterType") == "LOT_SIZE"}
    code, fx = await _public("/fapi/v1/exchangeInfo")
    if code == 200 and fx.get("symbols"):
        perp_steps: dict = {}
        perp_min: dict = {}
        for s in fx["symbols"]:
            for f in s.get("filters", []):
                if f.get("filterType") == "LOT_SIZE":
                    perp_steps[s["symbol"]] = float(f["stepSize"])
                elif f.get("filterType") in ("MIN_NOTIONAL", "NOTIONAL"):
                    perp_min[s["symbol"]] = float(
                        f.get("minNotional") or f.get("notional") or 5.0)
        _FILTER_CACHE["perp"] = perp_steps
        _FILTER_CACHE["perp_min"] = perp_min
    _FILTER_CACHE["ts"] = now
    if not _FILTER_CACHE["spot"] or not _FILTER_CACHE["perp"]:
        raise RuntimeError(
            f"exchangeInfo fetch failed (spot={bool(_FILTER_CACHE['spot'])} "
            f"perp={bool(_FILTER_CACHE['perp'])}) — no filter data")
    return (_FILTER_CACHE["spot"], _FILTER_CACHE["perp"],
            _FILTER_CACHE["perp_min"] or {})


async def _steps(
    symbols: list[str],
) -> dict[str, tuple[float | None, float | None, float]]:
    """Per symbol: (spot step or None, perp step or None, perp min notional).

    The legs are INDEPENDENT: momentum trades perp-only listings that have
    no spot LOT_SIZE — coupling the checks wrongly DEFERRED 7 legitimate
    exits in the live 09:09 cycle (2026-11-28). Callers must validate the
    leg(s) they actually use; a symbol unknown to BOTH maps is omitted."""
    spot, perp, perp_min = await _filter_maps()
    out: dict[str, tuple[float | None, float | None, float]] = {}
    for s in symbols:
        step_spot = spot.get(CARRY_SPOT_MAP.get(s, s))
        step_perp = perp.get(s)
        if step_spot is None and step_perp is None:
            continue
        out[s] = (step_spot, step_perp, perp_min.get(s, 5.0))
    return out


# ------------------------------------------------------------ order insert ---
async def _place(path: str, params: dict, *, post: bool = True,
                 host: str = PAPI_HOST) -> tuple[int, dict]:
    if settings.BINANCE_EXECUTOR_DRY_RUN:
        return 200, {"dry": True, "would_send": params}
    return await _signed(path, params, post=post, host=host)


# ================================================================== CARRY ====
async def carry_universe(top_n: int) -> list[tuple[str, str, float]]:
    """(perp, spot, net30d) ranked by the last ~30d of funding, live."""
    ranked: list[tuple[str, str, float]] = []
    for perp, spot in CARRY_SPOT_MAP.items():
        code, rows = await _public(
            "/fapi/v1/fundingRate", {"symbol": perp, "limit": 90})
        if code != 200 or not isinstance(rows, list) or not rows:
            continue
        net = sum(float(r["fundingRate"]) for r in rows)
        ranked.append((perp, spot, net))
    ranked.sort(key=lambda t: t[2], reverse=True)
    positive = [t for t in ranked if t[2] > 0]
    return positive[:top_n]


async def carry_tick() -> dict:
    """One carry cycle: sync from live -> exits -> top-up -> entries.

    State is derived from the live book every tick, and so is COVERAGE:
    every carry spot balance is matched against its perp short(s) and any
    uncovered remainder (>=2% of the spot leg; watcher tolerance is 5%) is
    topped up in the re-hedge step. A half-hedged pair must self-heal instead
    of alerting forever (2026-12-03, authorized by Vincent after the LINK
    49.1% / DYDX 50.6% residues needed manual re-shorts).
    """
    ok, why = await rails_ok()
    mode = "dry" if settings.BINANCE_EXECUTOR_DRY_RUN else "live"
    cycle = f"carry-{int(time.time())}"
    if not ok:
        await journal("CARRY_SKIP", mode=mode, cycle=cycle, note=why)
        return {"ok": False, "skip": why, "mode": mode}

    book = await live_book()
    shorts = {s: p for s, p in book["positions"].items()
              if p["amt"] < 0 and s in CARRY_SPOT_MAP}
    st = await load_state("carry", {"open": {}, "day_pnl": 0.0,
                                    "realized": 0.0, "day": None})
    budget = settings.BINANCE_EXECUTOR_CARRY_BUDGET_USD
    notional = (budget * settings.BINANCE_EXECUTOR_CARRY_ALLOC_PCT
                / max(1, settings.BINANCE_EXECUTOR_CARRY_TOP_N))
    actions: list[str] = []

    # --- state is DERIVED from the live book each tick (crash-safe) --------
    open_now: dict[str, dict] = {}
    for perp, pos in shorts.items():
        spot_sym = CARRY_SPOT_MAP[perp]
        mult = _perp_mult(perp, spot_sym)
        spot_amt = book["spot"].get(_spot_asset(spot_sym), 0.0)
        meta = (await _steps([perp])).get(perp)
        step_spot = (meta[0] if meta else None) or 0.0
        step_perp = (meta[1] if meta else None) or 0.0
        qty_spot = abs(pos["amt"]) * mult      # 1000-contracts: spot units
        open_now[perp] = {
            "spot": spot_sym, "qty": qty_spot,
            "qty_perp": abs(pos["amt"]),       # CONTRACT units (order size)
            "step_spot": step_spot, "step_perp": step_perp,
            "hedged": True, "spot_held": spot_amt >= qty_spot * 0.98,
            "entry": pos["entry"],
        }

    # --- coverage: which carry spot is NOT matched by a live short? -------
    # Per SPOT ASSET (one spot can back several perps: UNIUSDT <- UNIUSDC +
    # UNIUSDT). The old sync hard-coded hedged=True for every live short and
    # dropped spot legs with no short at all, so a pair whose spot outgrew
    # its short (failed perp leg; the entry loop then re-bought the spot)
    # never topped up — manual re-short was the only path.
    covered: dict[str, float] = {}
    for perp, pos in shorts.items():
        s = CARRY_SPOT_MAP[perp]
        # coverage in SPOT units: a 1000-contract short of 107,477 units
        # covers 107,477,000 SHIB, not 107,477
        covered[s] = covered.get(s, 0.0) + abs(pos["amt"]) * _perp_mult(perp, s)
    spot_to_perps: dict[str, list[str]] = {}
    for perp, s in CARRY_SPOT_MAP.items():
        spot_to_perps.setdefault(s, []).append(perp)
    topups: dict[str, float] = {}          # perp symbol -> uncovered qty
    for spot_sym, perps in spot_to_perps.items():
        sq = book["spot"].get(_spot_asset(spot_sym), 0.0)
        gap = sq - covered.get(spot_sym, 0.0)
        if sq <= 0 or gap < 0.02 * sq:      # <=2% = rounding dust (watcher 5%)
            continue
        primary = next((p for p in perps if p in shorts), None) or \
            next((p for p in perps if p == spot_sym), perps[0])
        topups[primary] = gap
        if primary in open_now:             # live short exists, spot is bigger
            open_now[primary]["hedged"] = False
            open_now[primary]["gap_qty"] = gap
    st["open"] = open_now
    await save_state("carry", st)

    # --- exits: funding-streak on held pairs -------------------------------
    for perp, meta in list(open_now.items()):
        code, rows = await _public("/fapi/v1/fundingRate",
                                   {"symbol": perp, "limit": 3})
        streak = 0
        if code == 200 and isinstance(rows, list):
            for r in rows:
                streak = streak + 1 if float(r["fundingRate"]) <= 0 else 0
        if streak >= settings.BINANCE_EXECUTOR_FUNDING_EXIT_STREAK:
            # perp CLOSE first (long spot may linger, never a naked short)
            code_p, r_p = await _place("/papi/v1/um/order", {
                "symbol": perp, "side": "BUY", "type": "MARKET",
                "quantity": _fmt_qty(meta.get("qty_perp", meta["qty"]),
                                     meta["step_perp"]),
                "positionSide": "SHORT"})
            await journal("CARRY_EXIT_PERP", symbol=perp, side="BUY",
                          qty=meta.get("qty_perp", meta["qty"]), mode=mode,
                          cycle=cycle,
                          result={"code": code_p, "resp": str(r_p)[:300]},
                          note=f"funding streak {streak}")
            if code_p == 200:
                code_s, r_s = await _place("/api/v3/order", {
                    "symbol": meta["spot"], "side": "SELL", "type": "MARKET",
                    "quantity": _fmt_qty(meta["qty"], meta["step_spot"])},
                    host=SPOT_HOST)
                await journal("CARRY_EXIT_SPOT", symbol=meta["spot"],
                              side="SELL", qty=meta["qty"], mode=mode,
                              cycle=cycle,
                              result={"code": code_s, "resp": str(r_s)[:300]})
                actions.append(f"exit {perp}")

    # --- re-hedge: top up every uncovered carry spot (self-heal) ----------
    st = await load_state("carry", {"open": {}})
    for perp, gap in topups.items():
        meta = (await _steps([perp])).get(perp)
        if meta is None or meta[1] is None:
            continue                          # perp LOT unknown -> defer
        step_spot, step_perp, min_notional = meta
        # gap is in SPOT units; a 1000-contract perp needs gap/1000 units
        qty_s = _fmt_qty(gap / _perp_mult(perp, CARRY_SPOT_MAP[perp]),
                         step_perp)
        if not qty_s or float(qty_s) <= 0:
            continue                          # below LOT_SIZE = dust
        code, t = await _public("/fapi/v1/ticker/price", {"symbol": perp})
        price = float(t.get("price") or 0) if code == 200 else 0.0
        if price <= 0 or float(qty_s) * price < min_notional:
            continue                          # below minNotional = dust
        code_p, r_p = await _place("/papi/v1/um/order", {
            "symbol": perp, "side": "SELL", "type": "MARKET",
            "quantity": qty_s, "positionSide": "SHORT"})
        await journal("CARRY_TOPUP", symbol=perp, side="SELL",
                      qty=float(qty_s), price=price,
                      notional=float(qty_s) * price, mode=mode, cycle=cycle,
                      result={"code": code_p, "resp": str(r_p)[:300]},
                      note=f"uncovered spot leg {gap:g}")
        if code_p == 200:
            rec = st.get("open", {}).get(perp)
            if rec is None:                   # bare spot leg: adopt it now
                st.setdefault("open", {})[perp] = {
                    "spot": CARRY_SPOT_MAP[perp],
                    "qty": float(_fmt_qty(gap, step_spot)) if step_spot
                    else gap,                        # SPOT units
                    "qty_perp": float(qty_s),                # CONTRACT units
                    "step_spot": step_spot or 0.0,
                    "step_perp": step_perp or 0.0,
                    "min_notional": min_notional,
                    "hedged": True, "gap_qty": 0.0, "spot_held": True,
                    "entry": price}
            else:
                rec["hedged"], rec["gap_qty"] = True, 0.0
            await save_state("carry", st)
            actions.append(f"top-up {perp} ({float(qty_s):g})")
        else:
            actions.append(f"RE-HEDGE pending {perp}")

    # --- entries: top liquid pairs with positive net30d not yet held -------
    cand = await carry_universe(settings.BINANCE_EXECUTOR_CARRY_TOP_N)
    # topup-only perps (bare spot legs) also count as held: re-buying that
    # spot is exactly how the residue doubled in the first place
    held = set(st.get("open", {})) | set(topups)
    for perp, spot_sym, net in cand:
        if perp in held or len(st.get("open", {})) >= \
                settings.BINANCE_EXECUTOR_CARRY_TOP_N:
            continue
        code, t = await _public("/fapi/v1/ticker/price", {"symbol": perp})
        if code != 200:
            continue
        price = float(t.get("price") or 0)
        if price <= 0:
            continue
        qty = notional / price
        meta = (await _steps([perp])).get(perp)
        if meta is None or meta[0] is None or meta[1] is None:
            await journal("CARRY_ENTRY_DEFER", symbol=perp, mode=mode,
                          cycle=cycle,
                          note="missing spot/perp LOT_SIZE filter data")
            continue
        step_spot, step_perp, min_notional = meta
        mult = _perp_mult(perp, spot_sym)
        if mult == 1.0:
            # 1:1 pairs keep the original joint rounding exactly
            qty = float(_fmt_qty(qty, min(step_spot, step_perp)))
            qty_spot = qty_p = qty
        else:
            # price is the PERP price: notional/price = CONTRACT units,
            # spot units = contracts x multiplier (1000SHIBUSDT: x1000)
            qty_spot = float(_fmt_qty(qty * mult, step_spot))
            qty_p = float(_fmt_qty(qty_spot / mult, step_perp))
        if qty_p * price < min_notional:
            await journal("CARRY_ENTRY_SKIP", symbol=perp, qty=qty_p,
                          price=price, notional=qty_p * price, mode=mode,
                          cycle=cycle, note=f"minNotional={min_notional}")
            continue
        # spot leg FIRST: fills -> then the perp short (never naked)
        code_s, r_s = await _place("/api/v3/order", {
            "symbol": spot_sym, "side": "BUY", "type": "MARKET",
            "quantity": _fmt_qty(qty_spot, step_spot)}, host=SPOT_HOST)
        await journal("CARRY_ENTRY_SPOT", symbol=spot_sym, side="BUY",
                      qty=qty_spot, price=price, notional=qty_spot * price,
                      mode=mode, cycle=cycle,
                      result={"code": code_s, "resp": str(r_s)[:300]})
        if code_s != 200:
            actions.append(f"deferred {perp} (spot did not fill)")
            continue
        code_p, r_p = await _place("/papi/v1/um/order", {
            "symbol": perp, "side": "SELL", "type": "MARKET",
            "quantity": _fmt_qty(qty_p, step_perp), "positionSide": "SHORT"})
        await journal("CARRY_ENTRY_PERP", symbol=perp, side="SELL",
                      qty=qty_p, price=price, notional=qty_p * price,
                      mode=mode, cycle=cycle,
                      result={"code": code_p, "resp": str(r_p)[:300]},
                      note=f"net30d={net:.5f}")
        st.setdefault("open", {})[perp] = {
            "spot": spot_sym, "qty": qty_spot, "qty_perp": qty_p,
            "step_spot": step_spot,
            "step_perp": step_perp, "hedged": code_p == 200,
            "spot_held": True, "entry": price}
        await save_state("carry", st)
        actions.append(f"entry {perp} ({qty_spot:g} @ {price:g})")
        if code_p != 200:
            actions.append(f"RE-HEDGE pending {perp}")

    book2 = await live_book()
    return {"ok": True, "mode": mode, "actions": actions,
            "open": sorted(st.get("open", {})),
            "equity": book2["equity"], "available": book2["available"]}


# ============================================================== MOMENTUM =====
async def formation_top(top_n: int) -> tuple[list[str], dict[str, float]]:
    """Rank ALL USDT/USDC perpetuals by 60x4h formation return (xsec rule)."""
    code, info = await _public("/fapi/v1/exchangeInfo")
    if code != 200:
        return [], {}
    syms = sorted({s["symbol"] for s in info.get("symbols", [])
                   if s.get("contractType") == "PERPETUAL"
                   and s.get("status") == "TRADING"
                   and s.get("quoteAsset") in ("USDT", "USDC")})
    mom: dict[str, float] = {}
    for i, s in enumerate(syms):
        code, kl = await _public("/fapi/v1/klines",
                                 {"symbol": s, "interval": "4h",
                                  "limit": KLINE_LIMIT})
        if code == 200 and isinstance(kl, list) and \
                len(kl) >= BARS_FORM * MIN_COVERAGE:
            closes = [float(k[4]) for k in kl][-BARS_FORM:]
            if closes[0] > 0:
                mom[s] = (closes[-1] - closes[0]) / closes[0]
        await asyncio.sleep(0.05)
    ranked = sorted(mom, key=mom.get, reverse=True)
    return ranked[:top_n], mom


async def momentum_tick() -> dict:
    ok, why = await rails_ok()
    mode = "dry" if settings.BINANCE_EXECUTOR_DRY_RUN else "live"
    cycle = f"mom-{int(time.time())}"
    if not ok:
        await journal("MOMENTUM_SKIP", mode=mode, cycle=cycle, note=why)
        return {"ok": False, "skip": why, "mode": mode}

    book = await live_book()
    longs = {s: p for s, p in book["positions"].items()
             if p["amt"] > 0 and s not in CARRY_SPOT_MAP}
    st = await load_state("momentum", {"basket": {}})
    # basket IS the live non-carry long book (carry-style derivation: the
    # challenge legs adopt automatically, phantom claims from any non-live
    # state — e.g. a dry run against the shared KV — drop, a crash can never
    # double-enter); richer tracked metadata is kept where it exists.
    held: dict[str, dict] = {}
    for sym, p in longs.items():
        meta = dict((st.get("basket") or {}).get(sym) or
                    {"entry": p["entry"], "mom": 0.0})
        meta["qty"] = abs(p["amt"])
        held[sym] = meta
    st["basket"] = held
    await save_state("momentum", st)
    top, mom = await formation_top(settings.BINANCE_EXECUTOR_MOMENTUM_TOP_N)
    actions: list[str] = []

    # exits (rotate rule): LIVE tracked legs that left the top-N; carry
    # shorts are never in `held` (filtered out of `longs`).
    for sym in sorted(set(held) - set(top)):
        pos = longs[sym]
        meta = (await _steps([sym])).get(sym)
        if meta is None or meta[1] is None:      # perp leg is all we need
            await journal("MOMENTUM_EXIT_DEFER", symbol=sym,
                          qty=abs(pos["amt"]), mode=mode, cycle=cycle,
                          note="no perp LOT_SIZE filter data")
            continue
        step_perp = meta[1]
        code, r = await _place("/papi/v1/um/order", {
            "symbol": sym, "side": "SELL", "type": "MARKET",
            "quantity": _fmt_qty(abs(pos["amt"]), step_perp),
            "positionSide": "LONG"})
        await journal("MOMENTUM_EXIT", symbol=sym, side="SELL",
                      qty=abs(pos["amt"]), mode=mode, cycle=cycle,
                      result={"code": code, "resp": str(r)[:300]},
                      note="left top-N formation")
        actions.append(f"exit {sym}")
        held.pop(sym, None)

    # entries: fresh top-N members not already held (never a carry pair)
    notional = settings.BINANCE_EXECUTOR_MOMENTUM_NOTIONAL_USD
    for sym in top:
        if sym in held or sym in CARRY_SPOT_MAP:
            continue
        code, t = await _public("/fapi/v1/ticker/price", {"symbol": sym})
        if code != 200:
            continue
        price = float(t.get("price") or 0)
        if price <= 0:
            continue
        meta = (await _steps([sym])).get(sym)
        if meta is None or meta[1] is None:      # perp leg is all we need
            await journal("MOMENTUM_ENTRY_DEFER", symbol=sym, mode=mode,
                          cycle=cycle, note="no perp LOT_SIZE filter data")
            continue
        _, step_perp, min_notional = meta
        qty = notional / price
        if qty * price < min_notional:
            await journal("MOMENTUM_ENTRY_SKIP", symbol=sym,
                          notional=notional, mode=mode, cycle=cycle,
                          note=f"minNotional={min_notional} not met")
            continue
        code, r = await _place("/papi/v1/um/order", {
            "symbol": sym, "side": "BUY", "type": "MARKET",
            "quantity": _fmt_qty(qty, step_perp), "positionSide": "LONG"})
        await journal("MOMENTUM_ENTRY", symbol=sym, side="BUY", qty=qty,
                      price=price, notional=notional, mode=mode, cycle=cycle,
                      result={"code": code, "resp": str(r)[:300]},
                      note=f"mom={mom.get(sym, 0):+.4f}")
        actions.append(f"entry {sym} ({notional} USD)")
        held[sym] = {"qty": qty, "entry": price,
                     "mom": mom.get(sym, 0.0)}

    st["basket"] = held
    st["top_n"] = top
    st["formation"] = {k: round(v, 5) for k, v in mom.items()
                       if k in top or k in held}
    await save_state("momentum", st)
    return {"ok": True, "mode": mode, "actions": actions, "top": top,
            "basket": sorted(held)}


# ============================================================ run/status =====
async def run_once(mode: str = "all") -> dict:
    """Operator/API trigger: sync + carry + momentum (or one leg)."""
    out: dict = {"ts": datetime.now(UTC).isoformat(timespec="seconds"),
                 "dry_run": settings.BINANCE_EXECUTOR_DRY_RUN}
    if mode in ("all", "carry", "sync"):
        out["carry"] = await carry_tick()
    if mode in ("all", "momentum"):
        out["momentum"] = await momentum_tick()
    if mode == "book":
        out["book"] = await live_book()
    return out


async def status() -> dict:
    """Read-only status for /api/v1/binance/executor/status + 4h follow-ups."""
    book = await live_book()
    carry_st = await load_state("carry", {"open": {}})
    mom_st = await load_state("momentum", {"basket": {}})
    # meaningful drift = book vs the executor's OWN state (desync signal);
    # since go-live the rotation makes the static env list reference-only.
    state_expected = sorted(set(carry_st.get("open", {}))
                            | set(mom_st.get("basket", {})))
    env_expected = [s for s in
                    settings.TRADING_WATCH_EXPECTED_PERP.split(",") if s]
    expected = state_expected or env_expected
    held_perps = sorted(book["positions"])
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(
            select(BinExecOrder).order_by(BinExecOrder.id.desc())
            .limit(15))).scalars().all()
        recent = [{"ts": r.ts.isoformat(timespec="seconds"),
                   "kind": r.kind, "symbol": r.symbol, "side": r.side,
                   "qty": r.qty, "mode": r.mode, "cycle": r.cycle,
                   "note": r.note,
                   "code": (r.result or {}).get("code")}
                  for r in rows]
    ok, why = await rails_ok()
    return {
        "name": "Binance Executor",
        "enabled": settings.BINANCE_EXECUTOR_ENABLED,
        "dry_run": settings.BINANCE_EXECUTOR_DRY_RUN,
        "kill_switch": settings.BINANCE_EXECUTOR_STOP,
        "rails": {"ok": ok, "why": why},
        "equity": book["equity"], "available": book["available"],
        "carry": {"open": sorted(carry_st.get("open", {})),
                  "budget": settings.BINANCE_EXECUTOR_CARRY_BUDGET_USD},
        "momentum": {"basket": sorted(mom_st.get("basket", {})),
                     "top_n": mom_st.get("top_n", [])},
        "book": {"held_perps": held_perps, "expected": expected,
                 "drift": sorted(set(held_perps) ^ set(expected)),
                 "env_expected": env_expected},
        "spot_float": book["spot"].get("USDT", 0.0),
        "recent_actions": recent,
    }


# =================================================================== loop ====
async def executor_loop() -> None:
    logger.info("[binance-executor] loop started (enabled=%s dry_run=%s "
                "carry_tick=%ss momentum_tick=%ss)",
                settings.BINANCE_EXECUTOR_ENABLED,
                settings.BINANCE_EXECUTOR_DRY_RUN,
                settings.BINANCE_EXECUTOR_CARRY_TICK_S,
                settings.BINANCE_EXECUTOR_MOMENTUM_TICK_S)
    next_carry = 0.0
    next_mom = 0.0
    while True:
        now = time.monotonic()
        try:
            if now >= next_carry:
                next_carry = now + settings.BINANCE_EXECUTOR_CARRY_TICK_S
                res = await carry_tick()
                logger.info("[binance-executor] carry: %s", json.dumps(res)[:500])
            if now >= next_mom:
                next_mom = now + settings.BINANCE_EXECUTOR_MOMENTUM_TICK_S
                res = await momentum_tick()
                logger.info("[binance-executor] momentum: %s",
                            json.dumps(res)[:500])
        except Exception:
            logger.exception("[binance-executor] cycle crashed")
        await asyncio.sleep(60)


def maybe_start_binance_executor_loop() -> asyncio.Task | None:
    if not settings.BINANCE_EXECUTOR_ENABLED:
        logger.info("[binance-executor] disabled (BINANCE_EXECUTOR_ENABLED=false)")
        return None
    return asyncio.create_task(executor_loop())
