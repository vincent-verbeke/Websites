# OpenViking HA Context DB (PC-A primary / PC-B fallback)

**Status: Blocked** (2026-11-29)

## Blockers (waiting on user)

- [ ] SSH pubkey from this workstation installed on PC-A (`wa@192.168.1.199`) and PC-B (`vincent@192.168.1.170`)
      (both ports reachable; `Permission denied (publickey,password)` — pubkey printed in session 2026-11-29)
- [ ] Q1: IPs — LAN `192.168.1.199` / `192.168.1.170` confirmed, or Tailscale IPs?
- [ ] Q2: cloud provider + API key env var (e.g. `openai` / `$OPENAI_API_KEY`) + embedding model/dimension + VLM model
- [ ] Q3: shared 32-char internal secret — generate (`openssl rand -hex 16`) or paste?
- [ ] Q4: pip source — public PyPI has `openviking 0.5.6` (alpha); confirm default PyPI OK
- [ ] Q5: service user — dedicated system user `openviking` (draft assumption), or run as `wa`/`vincent`/root?

## Verified upstream facts (volcengine/OpenViking, docs.openviking.ai, 2026-11-29)

- [x] pip `openviking` ships console scripts `ov`, `openviking`, `openviking-server`, `openviking-gateway`, `vikingbot`
      (pyproject `[project.scripts]`) → symlink `/opt/openviking/venv/bin/ov -> /usr/local/bin/ov`, **no npm needed**
- [x] Server config: `OPENVIKING_CONFIG_FILE` or `--config`; fields `server.host/port/root_api_key`,
      `storage.workspace`, `embedding.dense{provider,model,api_base,api_key,dimension,input}`,
      `vlm{provider,model,api_base,api_key,...}`; `${VAR}` env refs supported in `ov.conf`
- [x] Client config: `OPENVIKING_CLI_CONFIG_FILE` selects `ovcli.conf` (`url`, `api_key`, `root_api_key`, `timeout`); missing file = error
- [x] `openviking-server init` / `openviking-server doctor` are the documented setup/verify commands
- [x] `GET /health` endpoint exists (docs api/07-system); `ov health` CLI alternative
- [x] `embedding.dense.provider` accepts `openai` (OpenAI-compatible endpoints), `ollama`, `local`, `volcengine`, `azure`...
- [x] Spec constraint satisfied: cloud provider for `embedding.dense` + `vlm` keeps 16 GB RAM free (no local models)

## Implementation checklist

### Step 1 — Install on both nodes
- [ ] `/opt/openviking/venv` (Python 3.10+) + `pip install --upgrade openviking`
- [ ] `ov` symlinked at `/usr/local/bin/ov`
- [ ] `/etc/openviking/` + `/var/lib/openviking/workspace` created, owned by service user

### Step 2 — Configure + doctor
- [ ] `/etc/openviking/ov.conf`: bind `0.0.0.0:1933`, `root_api_key` = shared secret, `storage.workspace` set
- [ ] `embedding.dense` + `vlm` → cloud provider (no Ollama)
- [ ] `OPENVIKING_CONFIG_FILE=/etc/openviking/ov.conf /opt/openviking/venv/bin/openviking-server doctor` passes on both

### Step 3 — systemd
- [ ] `/etc/systemd/system/openviking.service` (Restart=always, RestartSec=3) on both
- [ ] `systemctl enable --now openviking`; `curl -s http://127.0.0.1:1933/health` → `"status":"ok"` on both

### Step 4 — PC-A → PC-B sync
- [ ] 60 s systemd timer, `rsync -az --delete`, gated on PC-A local `/health` passing (never push bad state)
- [ ] PC-A → PC-B passwordless SSH for the rsync user (created by setup)

### Step 5 — `ov-ha` failover wrapper
- [ ] `/usr/local/bin/ov-ha` on both PCs: health-check PC-A with 0.5 s connect timeout,
      healthy → `OPENVIKING_CLI_CONFIG_FILE=/etc/openviking/ovcli-pca.conf`, else warn stderr → `ovcli-pcb.conf`; `exec ov "$@"`
- [ ] Failover test: stop `openviking` on PC-A → `ov-ha ls viking://` runs on PC-B → restart PC-A

### Step 6 — Wire into Needle / JCODE / Antigravity
- [ ] Init dirs via `ov-ha`: `viking://memories/preferences/`, `viking://memories/events/`,
      `viking://resources/projects/`, `viking://skills/`
- [ ] Needle orchestrator task templates: pre-task `ov-ha find "<task keywords>"` (L0/L1), post-task
      outcome write to `viking://memories/events/`
- [ ] JCODE / Antigravity system instructions (`AGENTS.md` / `.jcode` rules) same pre/post protocol
- [ ] Final verification report: health on both PCs, failover test output, exact files modified

## Artifacts (drafted, syntax-checked, uncommitted until answers land)

| File | Purpose |
|---|---|
| `deploy/openviking/ov.conf.template` | server config (both nodes) |
| `deploy/openviking/ovcli.conf.template` | client config, rendered to `ovcli-pca.conf` / `ovcli-pcb.conf` |
| `deploy/openviking/openviking.service` | systemd unit |
| `deploy/openviking/openviking-sync.service` + `.timer` | health-gated PC-A→PC-B rsync (60 s) |
| `deploy/openviking/ov-sync.sh` | sync script: local `/health` gate + flock + explicit ssh identity |
| `deploy/openviking/ov-ha` | non-MCP failover wrapper |
| `deploy/openviking/setup.sh` | renders configs locally, pushes + bootstraps both nodes over SSH |
| `deploy/openviking/verify.sh` | health on both PCs + failover test (PC-A stopped, restarts via trap) |

## Step 6 edit targets (located 2026-11-29)

- Needle orchestrator: sibling repo `~/Coding/needle3` — task text lives in `needle3/tasks.py`
  (`REVIEW_PROMPT` + payload `text`), dispatched via `needle3/dispatch.py` (SSH forced-command `n3run`).
- JCODE rules: `~/.jcode/` (config.toml, memory/) + `~/Coding/AGENTS.md` (global) + `Websites/AGENTS.md`.
- Antigravity CLI: rules location to confirm (no `.antigravity` dir found yet — ask user).
- Note: `rg` is not installed on this workstation; use `grep -r`.
