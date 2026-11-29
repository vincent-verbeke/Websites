"""Notify-path tests for the trading watcher (Vincent 2026-11-29: live
alerts must NOT page him — they feed the daily summary; test rows still do).

Run:  uv run pytest tests/test_trading_watch_notify.py tests/test_trading_watch.py -q
Docs: docs/TRADING_WATCH_CLOUD.md §3, §7
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app.services import trading_watch as tw


class _FakeDb:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        return None


class _FakeSession:
    async def __aenter__(self):
        return _FakeDb()

    async def __aexit__(self, *exc):
        return False


def _run_with_stubbed_notify(test: bool) -> tuple[dict, dict]:
    calls = {"wa": 0, "sms": 0}
    real = (tw.AsyncSessionLocal, tw._send_whatsapp, tw._send_sms)

    async def wa(text: str) -> bool:
        calls["wa"] += 1
        return True

    def sms(text: str) -> str:
        calls["sms"] += 1
        return "sent"

    tw.AsyncSessionLocal = lambda: _FakeSession()
    tw._send_whatsapp, tw._send_sms = wa, sms
    try:
        out = asyncio.run(tw._persist_and_notify(
            ["carry DYDXUSDT: hedge mismatch 11.4% (perp -3020 vs spot 3408)"],
            {"perps": 20, "usdt": 795.0}, test=test))
    finally:
        (tw.AsyncSessionLocal, tw._send_whatsapp, tw._send_sms) = real
    return out, calls


def test_live_alert_persists_but_never_pages():
    out, calls = _run_with_stubbed_notify(test=False)
    assert calls == {"wa": 0, "sms": 0}, calls          # no push, daily summary
    assert out["event_id"].startswith("trading-alert-")
    assert out["whatsapp"] is False
    assert out["sms"].startswith("skipped")


def test_test_alert_still_pages_immediately():
    out, calls = _run_with_stubbed_notify(test=True)
    assert calls == {"wa": 1, "sms": 1}, calls          # E2E channel stays live
    assert out["whatsapp"] is True
    assert out["sms"] == "sent"
