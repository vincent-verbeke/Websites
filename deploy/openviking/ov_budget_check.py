#!/usr/bin/env python3
"""OpenAI embedding budget canary for OpenViking (runs on PC-A as wa).

Probes the embedding endpoint with a 3-word request (fraction of a cent).
On quota exhaustion (HTTP 402/429 with insufficient_quota / exceeded-quota),
sends ONE WhatsApp message to Vincent via the existing needle3 send path
(reply.send_reply -> POST https://api.kubotics.ch/api/whatsapp/send).

State file suppresses repeats until the budget works again (then it is
cleared, so the NEXT exhaustion alerts again). Transient/network errors
never alert (they are printed only).
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

OV_CONF = "/etc/openviking/ov.conf"
N3_DIR = "/home/wa/needle3"
STATE = "/home/wa/.local/state/ov-budget-alerted"


def load_embed_cfg() -> dict:
    with open(OV_CONF, encoding="utf-8") as f:
        return json.load(f)["embedding"]["dense"]


def probe(cfg: dict) -> tuple[int, str]:
    req = urllib.request.Request(
        cfg["api_base"].rstrip("/") + "/embeddings",
        data=json.dumps({"model": cfg["model"],
                         "input": "openviking budget canary"}).encode(),
        headers={"Authorization": f"Bearer {cfg['api_key']}",
                 "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, ""
    except urllib.error.HTTPError as e:
        return e.code, (e.read().decode(errors="replace") or "")[:600]
    except OSError as e:
        return -1, f"{type(e).__name__}: {e}"


def is_quota(status: int, body: str) -> bool:
    b = body.lower()
    return status in (402, 429) and any(
        s in b for s in ("insufficient_quota", "exceeded your current quota",
                         "insufficient balance", "billing", "credit"))


def send_whatsapp(text: str) -> bool:
    sys.path.insert(0, N3_DIR)
    os.environ.setdefault("N3_CONFIG", os.path.join(N3_DIR, "needle3.json"))
    from needle3.ctl import main  # reuse the battle-tested send path
    return main(["send", text]) == 0


def main() -> int:
    cfg = load_embed_cfg()
    status, body = probe(cfg)
    if status == 200:
        if os.path.exists(STATE):
            os.unlink(STATE)  # budget topped up -> re-arm
            print("budget OK again, alert re-armed")
        else:
            print("budget OK")
        return 0
    if is_quota(status, body):
        if os.path.exists(STATE):
            print("quota exhausted, already alerted")
            return 0
        msg = ("OpenViking budget alert: OpenAI embedding budget EXHAUSTED "
               f"(HTTP {status}). OpenViking semantic search degraded. "
               "Top up the OpenAI project budget, then this alert re-arms "
               "automatically. [ov-budget-check on PC-A]")
        ok = send_whatsapp(msg)
        if ok:
            os.makedirs(os.path.dirname(STATE), exist_ok=True)
            with open(STATE, "w", encoding="utf-8") as f:
                f.write(str(status))
        print(f"ALERT {'sent' if ok else 'FAILED (needle3 send)'}")
        return 0 if ok else 1
    # network/auth/config oddity: log only, no WhatsApp spam
    print(f"probe non-quota failure HTTP={status} body={body[:300]}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
