#!/usr/bin/env bash
# No-Docker WSL2 / Linux fallback launcher for QuorumPay (payrecon).
# Starts all 5 services locally with isolated SQLite DBs in .local_data/.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

case "$ROOT_DIR" in
  /mnt/[a-zA-Z]/*)
    echo "[WARN] Running under $ROOT_DIR (Windows NTFS via DrvFs)."
    echo "[WARN] SQLite WAL file locking is slower/unreliable on /mnt/c; prefer a WSL ext4 path (e.g. ~/payrecon)."
    ;;
esac

DATA_ROOT="$ROOT_DIR/.local_data"
mkdir -p "$DATA_ROOT/switch" "$DATA_ROOT/issuer" "$DATA_ROOT/acquirer" "$DATA_ROOT/recon"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  PYTHON_BIN="python"
fi

PIDS=()

cleanup() {
  echo ""
  echo "[run_local] Stopping all payrecon processes..."
  for pid in "${PIDS[@]:-}"; do
    if kill -0 "$pid" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
  echo "[run_local] Shutdown complete."
}
trap cleanup INT TERM EXIT

export MODE="${MODE:-resilient}"
export CHAOS_PROXY_URL="http://127.0.0.1:8100"
export SWITCH_URL="http://127.0.0.1:8001"
export ISSUER_URL="http://127.0.0.1:8002"
export ACQUIRER_URL="http://127.0.0.1:8003"
export RECONCILER_URL="http://127.0.0.1:8004"
export SWITCH_CONTROL_URL="http://127.0.0.1:9001"
export ISSUER_CONTROL_URL="http://127.0.0.1:9002"
export ACQUIRER_CONTROL_URL="http://127.0.0.1:9003"

# 1) Chaos proxy + static Cockpit UI (:8100)
NODE_NAME=chaos APP_PORT=8100 \
  "$PYTHON_BIN" -m uvicorn services.chaos.app:app --host 127.0.0.1 --port 8100 --workers 1 &
PIDS+=($!)

# 2) Issuer bank via supervisor (:8002 / :9002)
NODE_NAME=issuer NODE_ROLE=ISSUER APP_MODULE=services.bank.app:app \
  APP_PORT=8002 CONTROL_PORT=9002 DB_PATH="$DATA_ROOT/issuer/issuer.db" \
  "$PYTHON_BIN" -m services.supervisor &
PIDS+=($!)

# 3) Acquirer bank via supervisor (:8003 / :9003)
NODE_NAME=acquirer NODE_ROLE=ACQUIRER APP_MODULE=services.bank.app:app \
  APP_PORT=8003 CONTROL_PORT=9003 DB_PATH="$DATA_ROOT/acquirer/acquirer.db" \
  "$PYTHON_BIN" -m services.supervisor &
PIDS+=($!)

# 4) Switch coordinator via supervisor (:8001 / :9001)
NODE_NAME=switch APP_MODULE=services.switch.app:app \
  APP_PORT=8001 CONTROL_PORT=9001 DB_PATH="$DATA_ROOT/switch/switch.db" \
  "$PYTHON_BIN" -m services.supervisor &
PIDS+=($!)

# 5) Reconciler (:8004)
NODE_NAME=reconciler APP_PORT=8004 DB_PATH="$DATA_ROOT/recon/reconciler.db" \
  "$PYTHON_BIN" -m uvicorn services.reconciler.app:app --host 127.0.0.1 --port 8004 --workers 1 &
PIDS+=($!)

echo "[run_local] Waiting for all 5 services to report healthy..."
"$PYTHON_BIN" - <<'PY'
import sys, time, urllib.request
urls = [
    "http://127.0.0.1:8100/health",
    "http://127.0.0.1:8002/health",
    "http://127.0.0.1:8003/health",
    "http://127.0.0.1:8001/health",
    "http://127.0.0.1:8004/health",
]
deadline = time.monotonic() + 30.0
for url in urls:
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if resp.status == 200:
                    print(f"[run_local] healthy: {url}")
                    break
        except Exception:
            time.sleep(0.25)
    else:
        print(f"[run_local] TIMEOUT waiting for {url}", file=sys.stderr)
        sys.exit(1)
PY

echo "[run_local] Seeding fictional issuer and acquirer accounts..."
"$PYTHON_BIN" scripts/seed.py --issuer-url "http://127.0.0.1:8002" --acquirer-url "http://127.0.0.1:8003"

echo ""
echo "=========================================================="
echo "  QuorumPay Cockpit ready at:  http://localhost:8100/"
echo "  Press Ctrl+C to stop all services cleanly."
echo "=========================================================="
echo ""

wait
