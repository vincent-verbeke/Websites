#!/usr/bin/env bash
# verify.sh — health checks on both PCs + explicit failover test (Step 5 proof).
# Run from THIS workstation after setup.sh. Non-interactive, safe: PC-A is
# restarted at the end even if the test fails midway (trap).
set -euo pipefail
cd "$(dirname "$0")"
PC_A_IP="${PC_A_IP:?}"   # export before running, or edit here
PC_B_IP="${PC_B_IP:?}"
PC_A_USER="${PC_A_USER:-wa}"
PC_B_USER="${PC_B_USER:-vincent}"

echo "=== 1. Health PC-A ==="
ssh -o BatchMode=yes "$PC_A_USER@$PC_A_IP" 'curl -s http://127.0.0.1:1933/health; echo; systemctl is-active openviking'
echo "=== 2. Health PC-B ==="
ssh -o BatchMode=yes "$PC_B_USER@$PC_B_IP" 'curl -s http://127.0.0.1:1933/health; echo; systemctl is-active openviking'

echo "=== 3. ov-ha on PC-A (normal, should hit PC-A) ==="
ssh -o BatchMode=yes "$PC_A_USER@$PC_A_IP" 'sudo /usr/local/bin/ov-ha ls viking://'

echo "=== 4. Failover: stop openviking on PC-A ==="
cleanup() { ssh -o BatchMode=yes "$PC_A_USER@$PC_A_IP" 'sudo systemctl start openviking' || true; }
trap cleanup EXIT
ssh -o BatchMode=yes "$PC_A_USER@$PC_A_IP" 'sudo systemctl stop openviking'
sleep 1

echo "=== 5. ov-ha on PC-A (PC-A down -> must run on PC-B) ==="
ssh -o BatchMode=yes "$PC_A_USER@$PC_A_IP" '/usr/local/bin/ov-ha ls viking://'

echo "=== 6. Restart PC-A ==="
trap - EXIT; cleanup
sleep 3
ssh -o BatchMode=yes "$PC_A_USER@$PC_A_IP" 'curl -s http://127.0.0.1:1933/health; echo'

echo "VERIFY_COMPLETE"
