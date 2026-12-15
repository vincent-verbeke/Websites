"""Unit tests for the cloud trading watcher (pure logic — no network, no DB).

Run:  uv run pytest tests/test_trading_watch.py -q
Docs: docs/TRADING_WATCH_CLOUD.md
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app.core.config import settings
from app.services import trading_watch as tw


def _perp(sym: str, amt: float, px: float) -> dict:
    return {"symbol": sym, "positionAmt": str(amt), "entryPrice": str(px)}


def _healthy_book() -> tuple[list[dict], dict[str, float], dict[str, float]]:
    # mirrors the live book 2026-12-15: 5 carry shorts + 10 momentum legs
    perps = [
        _perp("CHRUSDT", -2512, 0.09), _perp("NEARUSDC", -66, 0.4),
        _perp("SFPUSDT", -195, 0.3),
        _perp("UNIUSDC", -6, 6.5), _perp("UNIUSDT", -95, 6.6),
        _perp("1000SHIBUSDT", -107477, 0.0031),
        _perp("BTWUSDT", 6, 1.9), _perp("DODOXUSDT", 340, 0.037),
        _perp("EDENUSDT", 500, 0.025), _perp("FIGHTUSDT", 1211, 0.01),
        _perp("ICNTUSDT", 40, 0.31), _perp("OUSDT", 16, 0.78),
        _perp("PIEVERSEUSDT", 900, 0.014), _perp("POWERUSDT", 104, 0.12),
        _perp("SHELLUSDT", 335, 0.037), _perp("SKYAIUSDT", 70, 0.18),
    ]
    spot = {"CHR": 2509.5, "NEAR": 66.2, "SFP": 194.8, "UNI": 101.1,
            "SHIB": 107_477_979.0}
    rates = {p["symbol"]: 0.0001 for p in perps}
    return perps, spot, rates


EXPECTED = settings.TRADING_WATCH_EXPECTED_PERP.split(",")


def test_healthy_book_is_clean():
    perps, spot, rates = _healthy_book()
    assert tw.evaluate(perps, spot, rates, expected=EXPECTED) == []


def test_missing_carry_perp_leg_alerts():
    perps, spot, rates = _healthy_book()
    perps = [p for p in perps if p["symbol"] != "SFPUSDT"]
    out = tw.evaluate(perps, spot, rates, expected=EXPECTED)
    assert any("SFPUSDT" in p and "GONE" in p for p in out)


def test_hedge_mismatch_above_5pct_alerts():
    perps, spot, rates = _healthy_book()
    spot["CHR"] = 2000.0
    out = tw.evaluate(perps, spot, rates, expected=EXPECTED)
    assert any("CHRUSDT" in p and "mismatch" in p for p in out)


def test_negative_funding_regime_alerts_sign_correctly():
    """Regression for the sign bug fixed 2026-11-01: shorts RECEIVE when
    rates>0; they PAY when rates<0, so negative rates must trip the alert."""
    perps, spot, rates = _healthy_book()
    rates = {k: -0.001 for k in rates}
    out = tw.evaluate(perps, spot, rates, expected=EXPECTED)
    assert any("funding" in p and "PAYING" in p for p in out), out


def test_positive_hot_funding_does_not_alert():
    perps, spot, rates = _healthy_book()
    rates = {k: 0.0005 for k in rates}   # hot receiving regime
    out = tw.evaluate(perps, spot, rates, expected=EXPECTED)
    assert not any("funding" in p for p in out), out


def test_position_drift_alerts_both_ways():
    perps, spot, rates = _healthy_book()
    out = tw.evaluate(perps + [_perp("HACKEDUSDT", 100, 1.0)], spot,
                      rates, expected=EXPECTED)
    assert any("NEW perp" in p and "HACKEDUSDT" in p for p in out)
    shrunk = [p for p in perps if p["symbol"] != "BTWUSDT"]
    out = tw.evaluate(shrunk, spot, rates, expected=EXPECTED)
    assert any("CLOSED perp" in p and "BTWUSDT" in p for p in out), out


def test_event_id_stable_per_minute_and_distinct_for_different_problems():
    a = tw.make_event_id(["p1", "p2"])
    b = tw.make_event_id(["p2", "p1"])       # order-independent
    c = tw.make_event_id(["different"])
    assert a == b
    assert a != c
    assert a.startswith("trading-alert-") and len(a.rsplit("-", 1)[-1]) == 8


def test_signed_qs_shape_never_contains_secret():
    settings.BINANCE_API_KEY, settings.BINANCE_API_SECRET = "TESTKEY", "TOPSECRET"
    try:
        qs, hdr = tw._signed_qs({"limit": 1})
        assert "limit=1" in qs and "signature=" in qs and "timestamp=" in qs
        assert "TOPSECRET" not in qs and "TOPSECRET" not in str(hdr)
        assert hdr["X-MBX-APIKEY"] == "TESTKEY"
        sig = qs.rsplit("signature=", 1)[1]
        assert len(sig) == 64 and all(c in "0123456789abcdef" for c in sig)
    finally:
        settings.BINANCE_API_KEY = settings.BINANCE_API_SECRET = ""


def test_sms_disabled_by_default_without_boto3():
    assert settings.TRADING_WATCH_SMS_ENABLED is False
    assert tw._send_sms("any text") == "disabled"


def test_shape_alerts_orders_and_trims():
    from datetime import UTC
    from datetime import datetime as dt
    from types import SimpleNamespace
    rows = [
        SimpleNamespace(event_id="trading-alert-1", created_at=dt(2026, 11, 1, 18, 24, tzinfo=UTC),
                        payload={"problems": ["hedge broken", "second"], "test": False}),
        SimpleNamespace(event_id="trading-alert-2", created_at=dt(2026, 11, 1, 18, 25, tzinfo=UTC),
                        payload={"problems": ["channel test"], "test": True}),
        SimpleNamespace(event_id=None, created_at=None, payload={}),
    ]
    out = tw.shape_alerts(rows)
    assert len(out) == 3
    assert out[0]["problems"] == ["hedge broken", "second"] and out[0]["test"] is False
    assert out[1]["test"] is True
    assert out[2]["event_id"] is None and out[2]["created_at"] is None
    assert out[0]["created_at"].startswith("2026-11-01T18:24")


def test_last_check_heartbeat_recorded():
    tw._record(True, {"perps": 13, "usdt": 26.97}, [])
    assert tw._last_check["ok"] is True
    assert tw._last_check["legs"] == 13 and tw._last_check["usdt"] == 26.97
    assert tw._last_check["ts"].endswith("+00:00") or "T" in tw._last_check["ts"]
    tw._record(False, {"perps": 12}, ["NEW perp positions vs expected: ['X']"])
    assert tw._last_check["ok"] is False
    assert tw._last_check["problems"] == ["NEW perp positions vs expected: ['X']"]
    assert tw._last_check["legs"] == 12


def test_aggregate_income_per_asset_since_nov1():
    rows = [
        {"symbol": "CHRUSDT", "incomeType": "FUNDING_FEE", "income": "1.25"},
        {"symbol": "CHRUSDT", "incomeType": "FUNDING_FEE", "income": "0.75"},
        {"symbol": "CHRUSDT", "incomeType": "COMMISSION", "income": "-0.10"},
        {"symbol": "QUSDT", "incomeType": "REALIZED_PNL", "income": "0.50"},
        {"symbol": "QUSDT", "incomeType": "COMMISSION", "income": "-0.05"},
        {"symbol": "AKEUSDT", "incomeType": "TRANSFER", "income": "2.0"},   # other bucket
        {"symbol": None, "incomeType": "FUNDING_FEE", "income": "0.01"},    # -> "?"
    ]
    out = tw.aggregate_income(rows)
    assert out["since"].startswith("2026-11-01")
    by = {a["symbol"]: a for a in out["assets"]}
    assert by["CHRUSDT"]["funding_usd"] == 2.0
    assert by["CHRUSDT"]["fees_usd"] == -0.10
    assert by["CHRUSDT"]["net_usd"] == 1.90
    assert by["CHRUSDT"]["events"] == 3
    assert by["QUSDT"]["realized_usd"] == 0.50 and by["QUSDT"]["net_usd"] == 0.45
    assert by["AKEUSDT"]["other_usd"] == 2.0
    assert by["?"]["funding_usd"] == 0.01
    assert out["totals"]["net_usd"] == round(1.90 + 0.45 + 2.0 + 0.01, 6)
    assert out["totals"]["events"] == 7
    assert out["rows"] == 7
    assert out["assets"] == sorted(out["assets"], key=lambda a: a["symbol"])


def test_expected_perp_follows_executor_state_then_falls_back():
    """Rotation-aware expected book (go-live 2026-11-28): the watch reads the
    executor's carry+momentum kv; empty/failed state -> static env list."""
    import asyncio

    from app.services import binance_executor as exsvc

    orig = exsvc.load_state

    async def fake(key, default=None):
        return {"open": {"CHRUSDT": {}, "SFPUSDT": {}}} if key == "carry" \
            else {"basket": {"ARIAUSDT": {}}}

    exsvc.load_state = fake
    try:
        out = asyncio.run(tw.expected_perp())
        assert out == ["ARIAUSDT", "CHRUSDT", "SFPUSDT"]

        async def empty(key, default=None):
            return {}

        exsvc.load_state = empty
        assert asyncio.run(tw.expected_perp()) == \
            settings.TRADING_WATCH_EXPECTED_PERP.split(",")

        async def boom(key, default=None):
            raise RuntimeError("db down")

        exsvc.load_state = boom
        assert asyncio.run(tw.expected_perp()) == \
            settings.TRADING_WATCH_EXPECTED_PERP.split(",")
    finally:
        exsvc.load_state = orig


def test_1000_contract_hedge_coverage_is_compared_in_spot_units():
    """1000SHIBUSDT (1 unit = 1000 SHIB) must be scaled before it is
    compared with the spot balance: 107,477 contract units cover
    107,477,000 SHIB, not 107,477 (else every 1000-prefixed carry leg
    reads as ~100% uncovered)."""
    spot = {"SHIB": 107_477_979.0}
    rates = {"1000SHIBUSDT": 0.0001}
    hedged = [_perp("1000SHIBUSDT", -107477, 0.0031)]
    out = tw.evaluate(hedged, spot, rates, expected=["1000SHIBUSDT"])
    assert not any("SHIB" in p for p in out), out
    # no short at all -> the bare spot leg must still be flagged unhedged
    out = tw.evaluate([], spot, rates, expected=[])
    assert any("SHIB" in p and "GONE" in p for p in out), out
    # a 1000x under-hedge (units mistaken for SHIB) must still alert
    out = tw.evaluate([_perp("1000SHIBUSDT", -1, 0.0031)], spot, rates,
                      expected=["1000SHIBUSDT"])
    assert any("SHIB" in p and "mismatch" in p for p in out), out
