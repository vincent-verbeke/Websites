# OpenViking HA Context DB (PC-A primary / PC-B fallback)

**Status: In Progress — deployed & verified, 1 external blocker** (2026-11-29)

## Blockers

- [x] SSH access from this workstation — SOLVED via dev-PC `.161` jump (pubkey pushed to both PCs; aliases `ssh pc-a/pc-b/dev-pc`)
- [x] Q1 IPs — LAN only (`192.168.1.199` / `192.168.1.170`), no Tailscale (user 2026-11-29)
- [x] Q2 providers — **choice B (split):** embeddings = OpenAI `text-embedding-3-small` (dedicated key, dim 1536),
      VLM = Xiaomi MiMo `mimo-v2.6-flash` via `token-plan-ams.xiaomimimo.com/v1`; **no local Ollama** (perf)
- [x] Q3 secret — generated `openssl rand -hex 16`, stored `~/.secrets/openviking-root.key` (laptop)
      **and** `~/.secrets/openviking-root.key` on KUROLIV-ROS `.161` (fingerprint `4baf8358841a`)
- [x] Q4 pip — public PyPI (`openviking 0.5.6`)
- [x] Q5 service user — dedicated system user `openviking` created on both PCs
- [ ] **OPEN (user action):** OpenAI project `proj_rZwNWrfii5vBXTBQEfTdCutd` has **no model access**
      (`/v1/models` = `[]`, all embedding calls → `403 model_not_found`).
      Fix: platform.openai.com → project → **Settings → Model access → enable `text-embedding-3-small`**.
      No config change needed afterwards; then re-run `openviking-server doctor` + `ov-ha reindex`.

## As-run deltas vs. original spec (0.5.6 reality)

1. **Namespaces:** `viking://memories/*` and `viking://skills` are INVALID scopes. Created the real equivalents:
   - `viking://user/needle/memories/preferences/`, `viking://user/needle/memories/events/`
   - `viking://resources/projects/`, `viking://resources/skills/`
2. **User data key required:** root key = admin only (`ROOT API keys cannot access tenant-scoped data`).
   Minted `default/needle` user keys — **one per node** (PC-A and PC-B are independent databases):
   `ovcli-pca.conf` carries the PC-A key, `ovcli-pcb.conf` the PC-B key (both via
   `ov admin register-user` + `regenerate-key --sudo`), propagated to all 4 hosts.
   Root key kept for `--sudo` admin ops. (Failover test caught the first, single-key attempt: `UNAUTHENTICATED`.)
3. **`OPENVIKING_LANG=en`** required or the `ov` CLI refuses to run (baked into `ov-ha`).
4. **Sync:** runs as `openviking@PC-A → openviking@PC-B` (vincent couldn't write the workspace;
   `openviking` shell set to `/bin/bash`, key-only auth). Health-gated + `flock`, 60 s timer.
5. **`ov-ha` also installed on hosts where agents run:** laptop `~/.local/bin/ov-ha` (npm CLI 0.5.4)
   and `.161` `~/.local/bin/ov-ha` (uv venv `~/.ov-venv`, pip 0.5.6) + user `ovcli` configs —
   otherwise Needle-dispatched tasks (which execute on `.161`) could not run the protocol.
6. **Budget alert (new requirement):** `ov_budget_check.py` canary + user timer on PC-A (6 h),
   probes OpenAI embeddings; on `402/429 insufficient_quota` sends ONE WhatsApp via needle3's
   `send` path, state file re-arms when budget works again. 403/model errors only log (no spam).
7. **Pre-existing dispatch break fixed:** `.161` `authorized_keys` pointed at
   `~/development/needle3/...` (repo moved to `~/Coding/needle3`) → added symlink
   `~/development/needle3 → ~/Coding/needle3`; `needle3 ctl sessions` now lists 157 dev sessions.
8. `ov` on PCs: venv at `/opt/openviking/venv`, symlinked `ov` + `openviking-server` to `/usr/local/bin`.

## Verified upstream facts (volcengine/OpenViking, docs.openviking.ai, 2026-11-29)

- [x] pip `openviking` ships console scripts `ov`, `openviking`, `openviking-server`, `openviking-gateway`, `vikingbot`
- [x] Server config: `OPENVIKING_CONFIG_FILE`; `server.host/port/root_api_key`, `storage.workspace`,
      `embedding.dense{...}`, `vlm{...}`; `${VAR}` env refs supported in `ov.conf`
- [x] Client config: `OPENVIKING_CLI_CONFIG_FILE` selects `ovcli.conf` (`url`, `api_key`, `root_api_key`)
- [x] `openviking-server doctor`; `GET /health` → `{"status":"ok","healthy":true,"version":"0.5.6","auth_mode":"api_key"}`
- [x] `embedding.dense.provider: "openai"` covers OpenAI + OpenAI-compatible endpoints (MiMo VLM)

## Implementation checklist

### Step 1 — Install on both nodes
- [x] `/opt/openviking/venv` (Python 3.14) + `pip install --upgrade openviking` (0.5.6, public PyPI)
- [x] `ov` symlinked at `/usr/local/bin/ov` (works with `OPENVIKING_LANG=en`)
- [x] `/etc/openviking/` + `/var/lib/openviking/workspace` owned by system user `openviking`

### Step 2 — Configure + doctor
- [x] `/etc/openviking/ov.conf`: `0.0.0.0:1933`, `root_api_key` = shared secret, workspace set, perms 640 root:openviking
- [x] `embedding.dense` → OpenAI cloud, `vlm` → MiMo cloud (no Ollama configured — doctor PASS)
- [x] `openviking-server doctor` on both: **Config/Python/Native/AGFS/Authentication/VLM/Disk PASS**;
      Embedding **FAIL = the OpenAI 403 above** (only open item); VikingBot WARN (optional, unused)

### Step 3 — systemd
- [x] `/etc/systemd/system/openviking.service` (Restart=always, RestartSec=3, Environment=OPENVIKING_CONFIG_FILE) on both
- [x] `systemctl enable --now openviking`; health `"status":"ok"` on BOTH (verified remotely + locally)

### Step 4 — PC-A → PC-B sync
- [x] 60 s `openviking-sync.timer` + health-gated `ov-sync.sh` (`curl /health` gate → skip on unhealthy PC-A; `flock`; `rsync -az --delete`)
- [x] SSH: dedicated key `/var/lib/openviking/.ssh/id_ed25519` PC-A → PC-B `openviking` user; clean run verified

### Step 5 — `ov-ha` failover wrapper
- [x] `/usr/local/bin/ov-ha` on both PCs (0.5 s connect-timeout health check, stderr warning, `exec ov "$@"`),
      `~/.local/bin/ov-ha` on laptop + `.161` (config-path + binary fallbacks)
- [x] Failover test: `verify.sh` **PASSED 2026-11-29 10:33Z** — PC-A stop → `ov-ha: WARNING ... failing over to PC-B` →
      `ov ls viking://` served full data from PC-B → PC-A restarted → `VERIFY_COMPLETE` (exit 0)

### Step 6 — Wire into Needle / JCODE / Antigravity
- [x] Dirs initialized (namespace-mapped, see delta 1) + smoke write:
      `viking://user/needle/memories/events/2026-11-29-openviking-ha-deploy.md` (stored; vectorizing waits on OpenAI fix)
- [x] Needle: pre/post protocol added to dev-session preamble in `needle3/daemon.py`
      (local repo + PC-A live copy, daemon restarted, dispatch re-verified) — repo commit: `feat(needle3): ...`
- [x] JCODE/Antigravity: `## 7. OpenViking Context DB — ov-ha Protocol` added to `~/Coding/AGENTS.md`
      on laptop **and** `.161` (single copy each, verified)
- [ ] Antigravity-specific rules dir not found (no `.antigravity/`); AGENTS.md §7 covers it if Antigravity reads AGENTS.md — **confirm with user**
- [x] Budget alert wired (delta 6); [ ] live-fire test of WhatsApp path pending (needs exhausted budget or manual send test)
- [x] Final verification report delivered in session (health both, failover output, file list below)

## Files modified / created

| Where | File |
|---|---|
| repo (committed) | `deploy/openviking/{ov.conf.template,ovcli.conf.template,openviking.service,openviking-sync.service,openviking-sync.timer,ov-sync.sh,ov-ha,setup.sh,verify.sh,ov_budget_check.py,ov-budget-check.service,ov-budget-check.timer}` |
| repo (committed) | `docs/features/openviking-ha-context-db.md`, `docs/features/openviking-ssh-setup.md` |
| PC-A | `/opt/openviking/venv`, `/usr/local/bin/{ov,openviking-server,ov-ha}`, `/etc/openviking/{ov.conf,ovcli-pca.conf,ovcli-pcb.conf}`, `/etc/systemd/system/{openviking.service,openviking-sync.service,openviking-sync.timer}`, `/usr/local/lib/openviking/ov-sync.sh`, `/var/lib/openviking/**` |
| PC-A (live app) | `/home/wa/needle3/needle3/daemon.py` (preamble; backup `.bak_ovha_20261129`), `/home/wa/.config/systemd/user/ov-budget-check.{service,timer}`, `/home/wa/needle3/ov_budget_check.py` |
| PC-B | same server-side set as PC-A (venv, bins, configs, `openviking.service`), workspace synced |
| laptop | `~/.local/bin/ov-ha`, `~/.config/openviking/ovcli-{pca,pcb}.conf`, `~/.secrets/{openviking-root.key,openai-embedding.key}`, `~/.ssh/config`, `~/Coding/AGENTS.md` §7, `~/Coding/needle3/needle3/daemon.py` |
| .161 (KUROLIV-ROS) | `~/.ov-venv` (uv), `~/.local/bin/ov-ha`, `~/.config/openviking/ovcli-*.conf`, `~/.secrets/openviking-root.key`, `~/Coding/AGENTS.md` §7, symlink `~/development/needle3` |
