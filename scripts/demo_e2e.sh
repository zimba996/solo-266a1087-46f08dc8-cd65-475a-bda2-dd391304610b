#!/usr/bin/env bash
# 一键端到端核对：全新临时数据目录 -> 种子 -> 启动 Flask+inotify 原进程
# -> scripts/e2e_check.py 跑完整剧本 -> 保留 server.log 与 e2e-result.json。
#
# 用法: bash scripts/demo_e2e.sh
# 可用环境变量: PORT（默认 8011）、PYTHON、RUN_DIR、KEEP_SERVER（默认 0，脚本结束即停）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

if [ -z "${PYTHON:-}" ]; then
  if [ -x "$REPO_ROOT/.venv/bin/python" ]; then
    PYTHON="$REPO_ROOT/.venv/bin/python"
  else
    PYTHON="$(command -v python3)"
  fi
fi
export PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"

PORT="${PORT:-8011}"
RUN_DIR="${RUN_DIR:-$(mktemp -d /tmp/torque-e2e.XXXXXX)}"
DATA="$RUN_DIR/data"
mkdir -p "$DATA"
EVIDENCE_DIR="$REPO_ROOT/evidence/runs/e2e-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$EVIDENCE_DIR"

echo "[e2e] python=$PYTHON"
echo "[e2e] run_dir=$RUN_DIR"
echo "[e2e] data=$DATA"
echo "[e2e] evidence=$EVIDENCE_DIR"

"$PYTHON" -m app.seed --data-dir "$DATA" --force

TORQUE_DATA_DIR="$DATA" \
TORQUE_PORT="$PORT" \
TORQUE_HOST="127.0.0.1" \
TORQUE_REVIEW_DELAY="0.25" \
"$PYTHON" -m app.server >"$RUN_DIR/server.log" 2>&1 &
SRV_PID=$!

cleanup() {
  if [ "${KEEP_SERVER:-0}" = "1" ]; then
    echo "[e2e] KEEP_SERVER=1，保留服务进程 pid=$SRV_PID (port $PORT)"
  else
    kill "$SRV_PID" 2>/dev/null || true
    wait "$SRV_PID" 2>/dev/null || true
  fi
  cp -f "$RUN_DIR/server.log" "$EVIDENCE_DIR/server.log" 2>/dev/null || true
  cp -f "$RUN_DIR/e2e-result.json" "$EVIDENCE_DIR/e2e-result.json" 2>/dev/null || true
  echo "[e2e] 日志/结果已复制到 $EVIDENCE_DIR"
}
trap cleanup EXIT

echo "[e2e] 等待服务健康检查 ..."
for i in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    echo "[e2e] 服务已就绪（${i}x0.5s）"
    break
  fi
  if ! kill -0 "$SRV_PID" 2>/dev/null; then
    echo "[e2e] 服务进程提前退出，server.log 末尾：" >&2
    tail -50 "$RUN_DIR/server.log" >&2 || true
    exit 1
  fi
  sleep 0.5
done

"$PYTHON" "$REPO_ROOT/scripts/e2e_check.py" \
  --base "http://127.0.0.1:$PORT" \
  --data "$DATA" \
  --run-dir "$RUN_DIR"

cp -f "$RUN_DIR/e2e-result.json" "$EVIDENCE_DIR/e2e-result.json" 2>/dev/null || true
echo "[e2e] 全部核对完成。RUN_DIR=$RUN_DIR"
