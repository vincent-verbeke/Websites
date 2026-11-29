#!/usr/bin/env bash
# setup.sh — one-shot OpenViking HA installer, run from THIS workstation.
# Renders configs locally, pushes to PC-A/PC-B over SSH, bootstraps remotely.
# Refuses to run with unfilled <PLACEHOLDER>s (no guessing).
set -euo pipefail
cd "$(dirname "$0")"

# ========================= ANSWERS (fill me) =========================
PC_A_IP="<PC_A_IP>"
PC_B_IP="<PC_B_IP>"
PC_A_USER="wa"
PC_B_USER="vincent"
SVC_USER="openviking"                       # Q5: service user
ROOT_KEY="<GENERATE_OR_PASTE_32_CHAR_SECRET>"   # Q3: shared internal secret
PROVIDER_API_BASE="<PROVIDER_API_BASE>"     # Q2: e.g. https://api.openai.com/v1
PROVIDER_API_KEY="${PROVIDER_API_KEY:?set PROVIDER_API_KEY in env}"  # Q2: value of your <API_KEY_ENV_VAR>
OV_EMBEDDING_MODEL="<EMBEDDING_MODEL>"      # Q2
OV_EMBEDDING_DIMENSION="<DIMENSION>"        # Q2
OV_VLM_MODEL="<VLM_MODEL>"                  # Q2
PIP_INDEX_URL="https://pypi.org/simple"     # Q4: default public PyPI
# ====================================================================

for v in PC_A_IP="$PC_A_IP" PC_B_IP="$PC_B_IP" ROOT_KEY="$ROOT_KEY" \
         PROVIDER_API_BASE="$PROVIDER_API_BASE" OV_EMBEDDING_MODEL="$OV_EMBEDDING_MODEL" \
         OV_EMBEDDING_DIMENSION="$OV_EMBEDDING_DIMENSION" OV_VLM_MODEL="$OV_VLM_MODEL"; do
  case "$v" in
    *'<'*|*'>'*) echo "ERROR: unfilled placeholder in config block: $v" >&2; exit 1;;
  esac
done

WORK="$(mktemp -d "$JCODE_SCRATCH_DIR/ov-setup.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

# ---------- render configs locally ----------
render() { sed -e "s|<NODE_IP>|$2|g" -e "s|<PC_A_IP>|${PC_A_IP}|g" -e "s|<PC_B_IP>|${PC_B_IP}|g" \
               -e "s|<SHARED_32_CHAR_SECRET>|${ROOT_KEY}|g" -e "s|<PC_B_SSH_USER>|${PC_B_USER}|g" "$1"; }
render ovcli.conf.template "$PC_A_IP" > "$WORK/ovcli-pca.conf"
render ovcli.conf.template "$PC_B_IP" > "$WORK/ovcli-pcb.conf"
render ov-ha            "$PC_A_IP" > "$WORK/ov-ha"
render ov-sync.sh       "$PC_A_IP" > "$WORK/ov-sync.sh"
sed -e "s|\${OPENVIKING_ROOT_API_KEY}|${ROOT_KEY}|g" \
    -e "s|\${OV_EMBEDDING_MODEL}|${OV_EMBEDDING_MODEL}|g" \
    -e "s|\${OV_VLM_MODEL}|${OV_VLM_MODEL}|g" \
    -e "s|\${OV_PROVIDER_API_BASE}|${PROVIDER_API_BASE}|g" \
    -e "s|\${OV_PROVIDER_API_KEY}|${PROVIDER_API_KEY}|g" \
    -e "s|\${OV_EMBEDDING_DIMENSION}|${OV_EMBEDDING_DIMENSION}|g" ov.conf.template > "$WORK/ov.conf"

# ---------- remote bootstrap (runs as root on a node) ----------
cat > "$WORK/bootstrap.sh" <<'BOOT'
set -euo pipefail
ROLE="$1"; PC_A_IP="$2"; PC_B_IP="$3"; SVC_USER="$4"; PIP_INDEX_URL="$5"
cd /tmp/ov-setup

# Step 1: user, dirs, venv, package, CLI symlink
id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --home /var/lib/openviking --shell /usr/sbin/nologin "$SVC_USER"
mkdir -p /etc/openviking /var/lib/openviking/workspace /usr/local/lib/openviking
python3 -m venv /opt/openviking/venv 2>/dev/null || { apt-get update -y && apt-get install -y python3-venv python3-pip rsync && python3 -m venv /opt/openviking/venv; }
/opt/openviking/venv/bin/pip install --upgrade pip -q
/opt/openviking/venv/bin/pip install --upgrade "openviking" -i "$PIP_INDEX_URL"
ln -sf /opt/openviking/venv/bin/ov /usr/local/bin/ov
ln -sf /opt/openviking/venv/bin/openviking-server /usr/local/bin/openviking-server
chown -R "$SVC_USER":"$SVC_USER" /var/lib/openviking
chmod 755 /etc/openviking

# Step 2: configs
install -m 644 -o root -g "$SVC_USER" ov.conf /etc/openviking/ov.conf
install -m 644 -o root -g "$SVC_USER" ovcli-pca.conf /etc/openviking/ovcli-pca.conf
install -m 644 -o root -g "$SVC_USER" ovcli-pcb.conf /etc/openviking/ovcli-pcb.conf

# Step 3: systemd
install -m 644 openviking.service /etc/systemd/system/openviking.service
# Step 5: failover wrapper (both nodes)
install -m 755 ov-ha /usr/local/bin/ov-ha

systemctl daemon-reload
systemctl enable --now openviking
sleep 3
systemctl is-active --quiet openviking
curl -fsS --max-time 5 http://127.0.0.1:1933/health | grep -q '"status"' && echo "HEALTH_OK $HOSTNAME"

# doctor (uses env from ov.conf literal values already rendered)
sudo -u "$SVC_USER" env OPENVIKING_CONFIG_FILE=/etc/openviking/ov.conf \
  /opt/openviking/venv/bin/openviking-server doctor || echo "DOCTOR_WARN (see output above)"

if [ "$ROLE" = "primary" ]; then
  # Step 4: sync PC-A -> PC-B
  install -m 755 ov-sync.sh /usr/local/lib/openviking/ov-sync.sh
  install -m 644 openviking-sync.service /etc/systemd/system/
  install -m 644 openviking-sync.timer /etc/systemd/system/
  systemctl daemon-reload && systemctl enable --now openviking-sync.timer
fi
echo "BOOTSTRAP_DONE $HOSTNAME"
BOOT

# ---------- push + run ----------
push_node() { # ip user role
  local ip="$1" user="$2" role="$3"
  ssh -o BatchMode=yes "$user@$ip" 'mkdir -p /tmp/ov-setup'
  scp -q "$WORK"/* "$user@$ip:/tmp/ov-setup/"
  ssh -o BatchMode=yes "$user@$ip" \
    "sudo bash /tmp/ov-setup/bootstrap.sh '$role' '$PC_A_IP' '$PC_B_IP' '$SVC_USER' '$PIP_INDEX_URL'"
}
push_node "$PC_A_IP" "$PC_A_USER" primary
push_node "$PC_B_IP" "$PC_B_USER" fallback

# PC-A -> PC-B rsync SSH key (Step 4 prerequisite)
ssh -o BatchMode=yes "$PC_A_USER@$PC_A_IP" "sudo bash -s" <<EOF
set -e
K=/var/lib/openviking/.ssh; mkdir -p \$K; chmod 700 \$K
[ -f \$K/id_ed25519 ] || ssh-keygen -t ed25519 -N '' -f \$K/id_ed25519 -q
chown -R $SVC_USER:$SVC_USER /var/lib/openviking
PUB=\$(cat \$K/id_ed25519.pub)
ssh -o BatchMode=yes $PC_B_USER@$PC_B_IP "grep -qF '\$PUB' ~/.ssh/authorized_keys 2>/dev/null || echo \"\$PUB\" >> ~/.ssh/authorized_keys"
EOF

echo "SETUP_COMPLETE — run ./verify.sh next (health + failover test)"
