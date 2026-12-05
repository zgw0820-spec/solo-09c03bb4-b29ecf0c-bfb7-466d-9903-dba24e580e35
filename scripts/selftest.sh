#!/usr/bin/env bash
# 一键自测：pytest 全量用例 + 启动真实 uvicorn + 黑盒 E2E 脚本。
# 用法: bash scripts/selftest.sh [端口]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
PORT="${1:-${BENCH_SELFTEST_PORT:-8123}}"
DATA_DIR="$ROOT/data-selftest"

echo "=================================================="
echo "[1/3] 运行 pytest 套件"
echo "=================================================="
python3 -m pytest tests/ -q

echo "=================================================="
echo "[2/3] 启动 uvicorn (127.0.0.1:${PORT})"
echo "=================================================="
rm -rf "$DATA_DIR"
BENCH_DATA_DIR="$DATA_DIR" \
BENCH_QUOTA_TOTAL=256 \
BENCH_STMIN_MS=8 \
BENCH_FRAME_TIMEOUT=1.5 \
BENCH_CONTROLLER_FC_TIMEOUT=3.0 \
  python3 -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
  > "$ROOT/data-selftest-uvicorn.log" 2>&1 &
SRV_PID=$!

cleanup() {
  kill "$SRV_PID" 2>/dev/null || true
  wait "$SRV_PID" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 60); do
  if curl -sf "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    echo "服务已就绪"
    break
  fi
  sleep 0.25
done

echo "=================================================="
echo "[3/3] 黑盒 E2E（断流隔离 + 序号错误 + 下载）"
echo "=================================================="
python3 scripts/e2e_check.py "http://127.0.0.1:${PORT}"

echo
echo "SELFTEST ALL PASS ✅  (uvicorn 日志: $ROOT/data-selftest-uvicorn.log)"
