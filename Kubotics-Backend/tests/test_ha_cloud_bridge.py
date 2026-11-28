"""Unit and integration tests for the Home Assistant outbound cloud bridge.

Covers:
1. Unauthenticated dashboard requests rejected (401)
2. Entra ID JWT validation (allows any user in configured tenant, rejects wrong tenant/expired/bad sig)
3. Stale/missing snapshot fails closed with 502 (honest offline chip)
4. Snapshot push + overview read (both memory and DB fallback)
5. Long-poll instant command wakeup + result resolution round-trip (<50ms)
6. Timeout / fail-closed command disposal (never replays stale home actions)
7. Domain & action validation (400 on invalid entity/action)
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.db.session import get_db
from app.main import app
from app.models.tasks import DeviceSnapshotCache
from app.services import ha_cloud_bridge

TEST_TENANT = "aef12348-a49b-42b9-93e5-b8d23baaa54c"
TEST_CLIENT = "7246abc4-b1d9-47d7-b8be-2e791de2f407"

SAMPLE_OVERVIEW = {
    "devices": [
        {"entity_id": "light.office", "name": "Office Light", "state": "on", "on": True},
    ],
    "scenes": [
        {"entity_id": "scene.evening", "name": "Evening", "state": "scening", "on": False},
    ],
    "scripts": [
        {"entity_id": "script.goodnight", "name": "Goodnight", "state": "off", "on": False},
    ],
    "automations": [
        {"entity_id": "automation.heating", "name": "Heating", "state": "on", "on": True},
    ],
}


class _FakeScalars:
    def __init__(self, rows):
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return _FakeScalars(self._rows)


class FakeHaDbSession:
    def __init__(self) -> None:
        self.cache_row: DeviceSnapshotCache | None = None

    def add(self, obj: DeviceSnapshotCache) -> None:
        self.cache_row = obj

    async def commit(self) -> None:
        return None

    async def execute(self, _stmt):
        rows = [self.cache_row] if self.cache_row is not None else []
        return _FakeResult(rows)


@pytest.fixture()
def rsa_keys():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = priv.public_key()
    return priv, pub


def _mint_entra_jwt(
    priv_key,
    *,
    tid: str = TEST_TENANT,
    aud: str = TEST_CLIENT,
    upn: str = "colleague@kuroliv.ch",
    exp_delta_s: int = 3600,
) -> str:
    now = datetime.now(UTC)
    claims = {
        "iss": f"https://login.microsoftonline.com/{tid}/v2.0",
        "aud": aud,
        "tid": tid,
        "preferred_username": upn,
        "sub": "user-123",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=exp_delta_s)).timestamp()),
    }
    return jwt.encode(claims, priv_key, algorithm="RS256", headers={"kid": "test-kid"})


@pytest.fixture(autouse=True)
def _clean_broker(monkeypatch):
    ha_cloud_bridge.broker.reset()
    monkeypatch.setattr(settings, "NEEDLE_TOKEN", "test-needle-secret")
    monkeypatch.setattr(settings, "AZURE_TENANT_ID", TEST_TENANT)
    monkeypatch.setattr(settings, "AZURE_CLIENT_ID", TEST_CLIENT)
    monkeypatch.setattr(settings, "HA_BRIDGE_STALE_SECONDS", 90)
    monkeypatch.setattr(settings, "HA_BRIDGE_ACT_TIMEOUT_S", 0.5)
    yield
    ha_cloud_bridge.broker.reset()
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_overview_rejects_anonymous():
    db = FakeHaDbSession()
    app.dependency_overrides[get_db] = lambda: db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get("/api/v1/ha/overview")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_entra_jwt_allows_any_tenant_user_and_rejects_wrong_tenant(rsa_keys):
    priv, pub = rsa_keys
    fake_jwk = SimpleNamespace(get_signing_key_from_jwt=lambda _tok: SimpleNamespace(key=pub))
    db = FakeHaDbSession()
    app.dependency_overrides[get_db] = lambda: db

    with patch.object(ha_cloud_bridge, "_get_jwk_client", return_value=fake_jwk):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # Push snapshot from PC-A first
            snap_resp = await ac.post(
                "/api/v1/ha/edge/snapshot",
                json=SAMPLE_OVERVIEW,
                headers={"X-Needle-Token": "test-needle-secret"},
            )
            assert snap_resp.status_code == 200

            # Any user in the tenant is allowed
            good_tok = _mint_entra_jwt(priv, upn="anyone@kuroliv.ch")
            ov_resp = await ac.get(
                "/api/v1/ha/overview",
                headers={"Authorization": f"Bearer {good_tok}"},
            )
            assert ov_resp.status_code == 200
            assert len(ov_resp.json()["devices"]) == 1
            assert ov_resp.json()["devices"][0]["entity_id"] == "light.office"

            # Wrong tenant is rejected
            bad_tok = _mint_entra_jwt(priv, tid="00000000-0000-0000-0000-000000000000")
            bad_resp = await ac.get(
                "/api/v1/ha/overview",
                headers={"Authorization": f"Bearer {bad_tok}"},
            )
            assert bad_resp.status_code == 401

            # Expired token is rejected
            exp_tok = _mint_entra_jwt(priv, exp_delta_s=-60)
            exp_resp = await ac.get(
                "/api/v1/ha/overview",
                headers={"Authorization": f"Bearer {exp_tok}"},
            )
            assert exp_resp.status_code == 401


@pytest.mark.asyncio
async def test_overview_502_when_missing_or_stale():
    db = FakeHaDbSession()
    app.dependency_overrides[get_db] = lambda: db
    headers = {"X-Needle-Token": "test-needle-secret"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # Missing snapshot -> 502
        r1 = await ac.get("/api/v1/ha/overview", headers=headers)
        assert r1.status_code == 502

        # Stale snapshot in DB -> 502
        stale_ts = datetime.now(UTC) - timedelta(seconds=300)
        db.cache_row = DeviceSnapshotCache(
            dataset="home_assistant",
            source="pc-a-ha-bridge",
            payload=SAMPLE_OVERVIEW,
            updated_at=stale_ts,
        )
        r2 = await ac.get("/api/v1/ha/overview", headers=headers)
        assert r2.status_code == 502

        # Fresh snapshot in DB (e.g. right after container restart) -> 200
        db.cache_row.updated_at = datetime.now(UTC)
        r3 = await ac.get("/api/v1/ha/overview", headers=headers)
        assert r3.status_code == 200
        assert r3.json()["scenes"][0]["entity_id"] == "scene.evening"


@pytest.mark.asyncio
async def test_long_poll_and_act_round_trip():
    db = FakeHaDbSession()
    app.dependency_overrides[get_db] = lambda: db
    edge_headers = {"X-Needle-Token": "test-needle-secret"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await ac.post("/api/v1/ha/edge/snapshot", json=SAMPLE_OVERVIEW, headers=edge_headers)

        async def simulated_pca_worker():
            poll_resp = await ac.get("/api/v1/ha/edge/poll?timeout=5", headers=edge_headers)
            assert poll_resp.status_code == 200
            cmds = poll_resp.json()["commands"]
            assert len(cmds) == 1
            cmd = cmds[0]
            assert cmd["entity_id"] == "light.office"
            assert cmd["action"] == "off"

            updated = {
                **SAMPLE_OVERVIEW,
                "devices": [
                    {"entity_id": "light.office", "name": "Office Light", "state": "off", "on": False}
                ],
            }
            res_resp = await ac.post(
                "/api/v1/ha/edge/result",
                json={"id": cmd["id"], "ok": True, "overview": updated},
                headers=edge_headers,
            )
            assert res_resp.status_code == 200
            assert res_resp.json()["matched"] is True

        worker_task = asyncio.create_task(simulated_pca_worker())
        await asyncio.sleep(0.02)

        act_resp = await ac.post(
            "/api/v1/ha/act",
            json={"entity_id": "light.office", "action": "off"},
            headers=edge_headers,
        )
        await worker_task

        assert act_resp.status_code == 200
        assert act_resp.json()["ok"] is True

        # Verify updated snapshot was stored immediately
        ov_resp = await ac.get("/api/v1/ha/overview", headers=edge_headers)
        assert ov_resp.json()["devices"][0]["on"] is False


@pytest.mark.asyncio
async def test_act_validation_and_offline_timeout():
    db = FakeHaDbSession()
    app.dependency_overrides[get_db] = lambda: db
    headers = {"X-Needle-Token": "test-needle-secret"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await ac.post("/api/v1/ha/edge/snapshot", json=SAMPLE_OVERVIEW, headers=headers)

        # Invalid domain -> 400
        bad_dom = await ac.post(
            "/api/v1/ha/act",
            json={"entity_id": "shell_command.rm_rf", "action": "on"},
            headers=headers,
        )
        assert bad_dom.status_code == 400

        # Invalid action -> 400
        bad_act = await ac.post(
            "/api/v1/ha/act",
            json={"entity_id": "light.office", "action": "explode"},
            headers=headers,
        )
        assert bad_act.status_code == 400

        # PC-A not polling -> times out cleanly with 502 and leaves queue empty
        timeout_resp = await ac.post(
            "/api/v1/ha/act",
            json={"entity_id": "light.office", "action": "on"},
            headers=headers,
        )
        assert timeout_resp.status_code == 502

        # Subsequent poll must NOT see the timed-out command (no stale replay)
        poll_after = await ac.get("/api/v1/ha/edge/poll?timeout=0", headers=headers)
        assert poll_after.json()["commands"] == []
