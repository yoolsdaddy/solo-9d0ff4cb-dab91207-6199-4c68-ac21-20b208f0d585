#!/usr/bin/env bash
# 不使用 Docker 时的本地联调启动脚本。
# 依赖（flask / dnslib / gunicorn）可安装到 $ROOT/.pylibs：
#   python3 -m pip install --target="$ROOT/.pylibs" flask dnslib gunicorn
# （本机若无 pip，可用 get-pip 引导；Docker Compose 则无需此脚本。）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
export PYTHONPATH="$ROOT/.pylibs${PYTHONPATH:+:$PYTHONPATH}"

AUTH_DNS_PORT="${AUTH_DNS_PORT:-5353}"
AUTH_CTRL_PORT="${AUTH_CTRL_PORT:-8081}"
WEB_PORT="${WEB_PORT:-8000}"
DNS_TIMEOUT="${DNS_TIMEOUT:-2.0}"

LOG_DIR="${LOG_DIR:-/tmp/dns-drill}"
mkdir -p "$LOG_DIR"

echo "[run-local] starting authoritative dnslib on udp :$AUTH_DNS_PORT + ctrl :$AUTH_CTRL_PORT"
DNS_HOST=0.0.0.0 DNS_PORT="$AUTH_DNS_PORT" CTRL_HOST=0.0.0.0 CTRL_PORT="$AUTH_CTRL_PORT" \
  "$PY" "$ROOT/authoritative/dns_authoritative.py" >"$LOG_DIR/auth.log" 2>&1 &
AUTH_PID=$!

echo "[run-local] starting Flask web on :$WEB_PORT"
AUTH_DNS_HOST=127.0.0.1 AUTH_DNS_PORT="$AUTH_DNS_PORT" \
  AUTH_CTRL_URL="http://127.0.0.1:$AUTH_CTRL_PORT" DNS_TIMEOUT="$DNS_TIMEOUT" WEB_PORT="$WEB_PORT" \
  "$PY" "$ROOT/web/app.py" >"$LOG_DIR/web.log" 2>&1 &
WEB_PID=$!

cleanup() {
  echo "[run-local] stopping pids $WEB_PID $AUTH_PID"
  kill "$WEB_PID" "$AUTH_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "[run-local] open http://127.0.0.1:$WEB_PORT  (logs: $LOG_DIR/{auth,web}.log)"
wait -n "$WEB_PID" "$AUTH_PID"
