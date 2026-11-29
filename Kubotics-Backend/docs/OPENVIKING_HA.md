# OpenViking HA Context Database — PC-A Primary / PC-B Fallback

**Last verified: 2026-11-29** · Feature spec: `docs/features/openviking-ha-context-db.md` (Websites repo)

Local, high-availability, **non-MCP** context database for agents (Needle orchestrator, JCODE,
Antigravity). Active/fallback across two 16 GB Ubuntu workstations; all model inference is **cloud**
(no local Ollama — preserved RAM/CPU).

## 1. Topology

```
                     ┌─────────────────────────────┐
  agents (CLI)       │  ov-ha wrapper (all hosts)  │  health-checks PC-A (0.5s connect)
  Needle / JCODE /   │  OPENVIKING_CLI_CONFIG_FILE │──┐ healthy ──► ovcli-pca.conf → PC-A
  Antigravity        └─────────────────────────────┘  └ down/warn ► ovcli-pcb.conf → PC-B
                                                                     │
   PC-A  192.168.1.199:1933  (primary,  ubuntu-automation, user wa)  │
   PC-B  192.168.1.170:1933  (fallback, ubuntu-services,  user vincent)
        ▲  rsync -az --delete every 60s, ONLY while PC-A /health passes
        └── openviking-sync.timer (PC-A) → SSH key /var/lib/openviking/.ssh → openviking@PC-B
```

- **Embeddings:** OpenAI `text-embedding-3-small` (dim 1536, `https://api.openai.com/v1`, dedicated key)
- **VLM:** Xiaomi MiMo `mimo-v2.6-flash` (`https://token-plan-ams.xiaomimimo.com/v1`, jcode key)
- **Auth:** `ov.conf.server.root_api_key` = shared 32-hex internal secret (admin/`--sudo` only).
  Per-node **user key** `default/needle` for data ops (`ovcli-pca.conf` ↔ PC-A DB, `ovcli-pcb.conf` ↔ PC-B DB —
  the two servers are independent databases, keys are NOT interchangeable).
- **Service user:** system account `openviking` (both PCs); login users `wa`/`vincent` are in group `openviking` (config read).

## 2. Host matrix

| Host | Role | `ov` | `ov-ha` | ovcli configs | Notes |
|---|---|---|---|---|---|
| PC-A `.199` | primary server | `/usr/local/bin/ov` (venv) | `/usr/local/bin/ov-ha` | `/etc/openviking/ovcli-{pca,pcb}.conf` | sync + budget-canary timers |
| PC-B `.170` | fallback server | `/usr/local/bin/ov` (venv) | `/usr/local/bin/ov-ha` | `/etc/openviking/ovcli-{pca,pcb}.conf` | workspace mirrors PC-A |
| KuroLIV laptop | JCODE host | npm `~/.local/bin/ov` | `~/.local/bin/ov-ha` | `~/.config/openviking/ovcli-*.conf` | SSH aliases: `pc-a`, `pc-b`, `dev-pc` |
| KUROLIV-ROS `.161` | dev PC (runs dispatched tasks) | `~/.ov-venv/bin/ov` (uv) | `~/.local/bin/ov-ha` | `~/.config/openviking/ovcli-*.conf` | `~/.local/bin` NOT in default PATH → use full path |

## 3. Install (as-run, per node)

```bash
# 1. service user + dirs
sudo useradd --system --home /var/lib/openviking --shell /usr/sbin/nologin openviking
sudo mkdir -p /etc/openviking /var/lib/openviking/workspace /usr/local/lib/openviking

# 2. isolated venv + package (public PyPI, openviking 0.5.6)
sudo python3 -m venv /opt/openviking/venv            # apt python3-venv if missing
sudo /opt/openviking/venv/bin/pip install --upgrade pip openviking
sudo ln -sf /opt/openviking/venv/bin/ov /usr/local/bin/ov
sudo ln -sf /opt/openviking/venv/bin/openviking-server /usr/local/bin/openviking-server
sudo chown -R openviking:openviking /var/lib/openviking
sudo usermod -aG openviking <login>                  # wa on PC-A, vincent on PC-B

# 3. configs (see §4) → /etc/openviking/, perms 640 root:openviking

# 4. systemd (see §5) → enable --now openviking; then:
curl -s http://127.0.0.1:1933/health                # {"status":"ok",...}
sudo -u openviking env OPENVIKING_CONFIG_FILE=/etc/openviking/ov.conf OPENVIKING_LANG=en \
  /opt/openviking/venv/bin/openviking-server doctor  # all checks PASS

# 5. user data key (root key cannot access tenant data!):
sudo OPENVIKING_CLI_CONFIG_FILE=/etc/openviking/ovcli-<node>.conf \
  ov admin register-user default needle --sudo
sudo OPENVIKING_CLI_CONFIG_FILE=/etc/openviking/ovcli-<node>.conf \
  ov admin regenerate-key default needle --sudo      # → put returned api_key into ovcli-<node>.conf
```

> `ov` refuses to run without a display language: always `OPENVIKING_LANG=en` (baked into `ov-ha`).

## 4. Config files

### `/etc/openviking/ov.conf` (server; `OPENVIKING_CONFIG_FILE` selects it)
```jsonc
{
  "server": { "host": "0.0.0.0", "port": 1933, "auth_mode": "api_key",
              "root_api_key": "<shared 32-hex secret>", "cors_origins": ["*"] },
  "storage": { "workspace": "/var/lib/openviking/workspace" },
  "embedding": { "dense": { "provider": "openai", "model": "text-embedding-3-small",
      "api_base": "https://api.openai.com/v1", "api_key": "<OPENAI_KEY>",
      "dimension": 1536, "input": "text" } },
  "vlm": { "provider": "openai", "model": "mimo-v2.6-flash",
      "api_base": "https://token-plan-ams.xiaomimimo.com/v1", "api_key": "<MIMO_KEY>",
      "temperature": 0, "max_retries": 3, "thinking": false },
  "log": { "level": "INFO" }
}
```
Repo templates: `deploy/openviking/{ov.conf.template,ovcli.conf.template}` (rendered by `setup.sh`).

### `ovcli-*.conf` (client; `OPENVIKING_CLI_CONFIG_FILE` selects it)
```jsonc
{ "url": "http://<node-ip>:1933", "api_key": "<this node's default/needle user key>",
  "root_api_key": "<shared secret>", "timeout": 60, "output": "table" }
```

## 5. systemd units

- **`openviking.service`** (both nodes): `User=openviking`, `Environment=OPENVIKING_CONFIG_FILE=/etc/openviking/ov.conf`,
  `ExecStart=/opt/openviking/venv/bin/openviking-server`, `Restart=always`, `RestartSec=3`.
- **`openviking-sync.{service,timer}`** (PC-A only): timer `OnUnitActiveSec=60` → `ov-sync.sh`:
  skips unless `curl http://127.0.0.1:1933/health` passes (unhealthy PC-A can never overwrite PC-B),
  `flock` (non-blocking), `rsync -az --delete -e "ssh -i /var/lib/openviking/.ssh/id_ed25519" … → openviking@PC-B`.
  PC-B's `openviking` shell is `/bin/bash` + trusts PC-A's key (key-only auth, no password).
- **`ov-budget-check.{service,timer}`** (PC-A, `wa` *user* units): every 6 h runs
  `~/needle3/ov_budget_check.py` → 3-word OpenAI embedding probe; on `402/429 insufficient_quota`
  sends **one** WhatsApp via needle3's `send` path (`POST https://api.kubotics.ch/api/whatsapp/send`),
  state file `~/.local/state/ov-budget-alerted` suppresses repeats until the budget works again
  (then re-arms). Non-quota errors (403/network) only log — no spam.

## 6. `ov-ha` failover wrapper (all 4 hosts)

`/usr/local/bin/ov-ha` (PCs) / `~/.local/bin/ov-ha` (laptop, `.161`):

1. `curl --connect-timeout 0.5 http://192.168.1.199:1933/health`
2. OK → `OPENVIKING_CLI_CONFIG_FILE=…/ovcli-pca.conf`; else stderr warning → `ovcli-pcb.conf`
3. `exec ov "$@"`

Fallbacks baked in: user config dir (`~/.config/openviking`) when `/etc/openviking` is unreadable;
`ov` resolved from PATH → `~/.ov-venv/bin/ov` → `/usr/local/bin/ov`; `OPENVIKING_LANG=en`.

**Failover test (passed 2026-11-29):** `PC_A_IP=… PC_B_IP=… bash deploy/openviking/verify.sh`
stops PC-A → `ov-ha ls viking://` serves full data from PC-B → restarts PC-A → `VERIFY_COMPLETE`.

## 7. Namespaces (v0.5.6 reality — the spec's URIs were wrong)

| Spec said | Actual (created) |
|---|---|
| `viking://memories/preferences/` | `viking://user/needle/memories/preferences/` |
| `viking://memories/events/` | `viking://user/needle/memories/events/` |
| `viking://resources/projects/` | `viking://resources/projects/` ✅ |
| `viking://skills/` | `viking://resources/skills/` |

Valid top-level scopes: `agent`, `resources`, `system`, `user` (`viking://memories`, `viking://skills` → `INVALID_URI`).

## 8. Agent integration (no MCP) — pre/post protocol

Wired in **`~/Coding/AGENTS.md` §7** (laptop + `.161`; Antigravity also reads AGENTS.md) and in the
Needle dev-session preamble (`needle3/daemon.py`, commit `36e672f`, live on PC-A):

- **BEFORE a task:** `ov-ha find "<task keywords>"` → use relevant L0/L1 (`abstract`/`overview`)
- **AFTER done/error:** `ov-ha write viking://user/needle/memories/events/YYYY-MM-DD-<slug>.md --content "<outcome>" --mode create`

## 9. Secrets inventory (values never committed)

| Secret | Locations |
|---|---|
| shared root key (32-hex, fp `4baf8358841a`) | `~/.secrets/openviking-root.key` on laptop **and** `.161`; `/etc/openviking/ov.conf` + `ovcli-*.conf` on both PCs |
| OpenAI embedding key (`sk-proj-…`) | `~/.secrets/openai-embedding.key` (laptop); both PCs' `/etc/openviking/ov.conf` |
| MiMo key | laptop `~/.config/jcode/openai-compatible.env`; both PCs' `ov.conf` |
| `default/needle` user keys | one per node inside that node's `ovcli-pca/pcb.conf` (all 4 hosts) |
| sync SSH key | `/var/lib/openviking/.ssh/id_ed25519` on PC-A; pubkey in PC-B `openviking`'s `authorized_keys` |

## 10. Verification checklist / troubleshooting

```bash
curl -s http://192.168.1.199:1933/health         # and .170 → "status":"ok"
ssh pc-a 'sudo systemctl is-active openviking openviking-sync.timer'
ov-ha ls viking://                               # works from any of the 4 hosts
ov-ha find "some context"                        # proves embeddings end-to-end
ov-ha write viking://user/needle/memories/events/test.md --content "t" --mode create && \
ov-ha read viking://user/needle/memories/events/test.md
```

| Symptom | Cause / fix |
|---|---|
| `403 model_not_found` from OpenAI | Project **Model access** disabled → platform.openai.com → project → Settings → Model access |
| `[PERMISSION_DENIED] ROOT API keys cannot access tenant-scoped data` | using root key for data ops → use per-node `api_key` (`default/needle`) |
| `OpenViking needs a display language` | `OPENVIKING_LANG=en` |
| `UNAUTHENTICATED: Invalid API key` on failover | user keys are per-node DBs → re-mint on that node, propagate its `ovcli-pcb/pca.conf` |
| `ov sync` rsync `Permission denied` | target user must own the workspace → sync as `openviking@PC-B`, not `vincent` |
| `n3 verb rejected (rc=127)` from Needle | dev-PC `authorized_keys` points at old path → symlink `~/development/needle3 → ~/Coding/needle3` |
| doctor Embedding FAIL but API fine | run `ov-ha reindex <uri>` after enabling model access |

## 11. Day-2 operations

- **Upgrade:** `sudo /opt/openviking/venv/bin/pip install -U openviking` on PC-A, verify, then PC-B; restart `openviking`.
- **Budget top-up alert:** fires on WhatsApp when OpenAI quota exhausts; re-arms automatically after a successful probe.
- **PC-B read-only use:** fallback serves reads; writes should go to PC-A (sync is one-way; PC-B changes are overwritten every 60 s).
- **Adding another agent host:** install `ov` + `ov-ha` + both `ovcli-*.conf` (copy from any host) + `OPENVIKING_LANG` (wrapper handles it).
