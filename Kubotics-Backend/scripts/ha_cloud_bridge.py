#!/usr/bin/env python3
"""ha_cloud_bridge — Outbound-only Home Assistant cloud connector for PC-A.

Runs on PC-A alongside `ha_bridge.py` (`wa-web`), talking locally to the HA VM
(`192.168.1.200:8123`) and initiating ONLY outbound HTTPS connections to
`Kubotics-Backend` (`https://api.kubotics.ch/api/v1/ha/edge/*`):

  1. Snapshot + Heartbeat loop:
     Reads `ha_bridge.overview()` locally every 3s; pushes to cloud immediately
     whenever any entity state/name changes, or every 30s as a liveness heartbeat.
  2. Long-poll Command loop:
     Holds an outbound `GET /ha/edge/poll?timeout=20` request. The instant a
     user clicks a button in the cloud dashboard, executes `ha_bridge.act()`
     against the local HA VM and posts `{id, ok, result/error, overview}` to
     `POST /ha/edge/result`.

Zero inbound ports or external tunnel tools/subscriptions required.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx

import ha_bridge

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [ha-cloud-bridge] %(levelname)s %(message)s",
)
logger = logging.getLogger("ha_cloud_bridge")


def _resolve_config() -> tuple[str, str]:
    base = os.environ.get("HA_CLOUD_BACKEND_URL", "").strip()
    tok = (
        os.environ.get("HA_CLOUD_TOKEN") or os.environ.get("NEEDLE_TOKEN") or ""
    ).strip()

    n3_cfg = Path("/home/wa/needle3/needle3.json")
    if (not base or not tok) and n3_cfg.is_file():
        try:
            data = json.loads(n3_cfg.read_text(encoding="utf-8"))
            if not base and data.get("backend_url"):
                base = str(data["backend_url"]).rstrip("/") + "/api/v1"
            if not tok and data.get("needle_token"):
                tok = str(data["needle_token"]).strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not read needle3.json fallback: %s", exc)

    return (
        (base or "https://api.kubotics.ch/api/v1").rstrip("/"),
        tok or "n3-local-dev-token",
    )


BACKEND_BASE, BRIDGE_TOKEN = _resolve_config()
LOCAL_POLL_INTERVAL_S = float(os.environ.get("HA_LOCAL_POLL_S", "3.0"))
HEARTBEAT_INTERVAL_S = float(os.environ.get("HA_HEARTBEAT_S", "30.0"))
LONG_POLL_TIMEOUT_S = float(os.environ.get("HA_LONG_POLL_S", "20.0"))


def _headers() -> dict[str, str]:
    return {
        "X-Needle-Token": BRIDGE_TOKEN,
        "Content-Type": "application/json",
    }


def _canonical(obj: dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


async def snapshot_loop(client: httpx.AsyncClient) -> None:
    """Watch local HA state and push diffs + 30s heartbeats to cloud backend."""
    last_digest = ""
    last_push_mono = 0.0

    while True:
        try:
            ov = await asyncio.to_thread(ha_bridge.overview)
            digest = _canonical(ov)
            now_m = time.monotonic()
            if digest != last_digest or (now_m - last_push_mono) >= HEARTBEAT_INTERVAL_S:
                resp = await client.post(
                    f"{BACKEND_BASE}/ha/edge/snapshot",
                    json=ov,
                    headers=_headers(),
                    timeout=12.0,
                )
                if resp.status_code == 200:
                    last_digest = digest
                    last_push_mono = now_m
                else:
                    logger.warning(
                        "snapshot push HTTP %s: %s", resp.status_code, resp.text[:160]
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("snapshot_loop error: %s: %s", type(exc).__name__, exc)

        await asyncio.sleep(LOCAL_POLL_INTERVAL_S)


async def _execute_one(cmd: dict[str, Any]) -> dict[str, Any]:
    cid = str(cmd.get("id") or "")
    entity_id = str(cmd.get("entity_id") or "")
    action = str(cmd.get("action") or "toggle")
    try:
        res = await asyncio.to_thread(ha_bridge.act, entity_id, action)
        ov = await asyncio.to_thread(ha_bridge.overview)
        logger.info("executed %s -> %s (ok)", action, entity_id)
        return {"id": cid, "ok": True, "result": res, "overview": ov}
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "act failed (%s %s): %s: %s", entity_id, action, type(exc).__name__, exc
        )
        return {
            "id": cid,
            "ok": False,
            "error": f"{type(exc).__name__}: {str(exc)[:140]}",
        }


async def command_poll_loop(client: httpx.AsyncClient) -> None:
    """Hold outbound HTTPS long-poll to cloud backend and execute HA commands."""
    backoff_s = 1.0
    while True:
        try:
            resp = await client.get(
                f"{BACKEND_BASE}/ha/edge/poll",
                params={"timeout": LONG_POLL_TIMEOUT_S},
                headers=_headers(),
                timeout=LONG_POLL_TIMEOUT_S + 10.0,
            )
            if resp.status_code != 200:
                logger.warning("poll HTTP %s: %s", resp.status_code, resp.text[:160])
                await asyncio.sleep(min(backoff_s, 15.0))
                backoff_s = min(backoff_s * 2.0, 15.0)
                continue

            backoff_s = 1.0
            commands = (resp.json() or {}).get("commands") or []
            for cmd in commands:
                if not isinstance(cmd, dict) or not cmd.get("id"):
                    continue
                payload = await _execute_one(cmd)
                await client.post(
                    f"{BACKEND_BASE}/ha/edge/result",
                    json=payload,
                    headers=_headers(),
                    timeout=12.0,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("command_poll_loop error: %s: %s", type(exc).__name__, exc)
            await asyncio.sleep(min(backoff_s, 15.0))
            backoff_s = min(backoff_s * 2.0, 15.0)


async def main() -> None:
    logger.info(
        "starting HA outbound cloud bridge -> %s (HA=%s)",
        BACKEND_BASE,
        ha_bridge.HA_URL,
    )
    limits = httpx.Limits(max_keepalive_connections=4, max_connections=8)
    async with httpx.AsyncClient(limits=limits) as client:
        await asyncio.gather(
            snapshot_loop(client),
            command_poll_loop(client),
        )


if __name__ == "__main__":
    asyncio.run(main())
