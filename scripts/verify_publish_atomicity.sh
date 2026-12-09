#!/usr/bin/env bash
# 配方发布提交协议 · 一键实测与证据收集。
#
# 做三件事：
#   1) 在 strace 下运行 scripts/publish_atomicity_check.py：
#      S1 慢写窗口内网页录入 + inotify 验件均用旧已发布版 v2.0；
#      S2 写失败后状态不变、同一版号同进程重试成功；
#      S3 两笔不同版号并发发布都成功，新解释器重启后两版可查。
#      记录每笔发布毫秒级完成时刻与窗口判定版号（summary JSON）。
#   2) 起两个真实 Flask 服务跑 scripts/publish_http_check.py：
#      fail-once 服务验证页面 API 的失败提示 + 同版号 HTTP 重试；
#      slow=3s 服务（本身在 strace 下）验证 HTTP 录入与 inbox 在慢写窗口用旧版。
#   3) 汇总 strace 关键摘录、判定记录与最终配方文件到 evidence/runs/。
#
# 用法: bash scripts/verify_publish_atomicity.sh
# 环境变量:
#   PYTHON          Python 解释器（默认优先 .venv/bin/python，其次 python3）
#   PYTHONPATH      额外模块路径（脚本会追加仓库根）
#   STRACE_BIN      strace 可执行文件（或自带 LD_LIBRARY_PATH 的启动脚本）
#   EVIDENCE_DIR    证据目录（默认 evidence/runs/publish-atomicity-<时间戳>）
#   PORT_FAIL/PORT_SLOW 两个 HTTP 核对服务端口（默认 8012/8013）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

TS="$(date +%Y%m%d-%H%M%S)"
EVIDENCE_DIR="${EVIDENCE_DIR:-$REPO_ROOT/evidence/runs/publish-atomicity-$TS}"
RUN_DIR="$(mktemp -d /tmp/torque-pubatomic.XXXXXX)"
DRIVER_DATA="$RUN_DIR/driver-data"
FAIL_DATA="$RUN_DIR/http-fail-data"
SLOW_DATA="$RUN_DIR/http-slow-data"
PORT_FAIL="${PORT_FAIL:-8012}"
PORT_SLOW="${PORT_SLOW:-8013}"
SLOW_SECONDS="${SLOW_SECONDS:-3.0}"
mkdir -p "$EVIDENCE_DIR" "$DRIVER_DATA" "$FAIL_DATA" "$SLOW_DATA"

echo "[verify] repo=$REPO_ROOT"
echo "[verify] run_dir=$RUN_DIR"
echo "[verify] evidence=$EVIDENCE_DIR"

# ---- Python ----
if [ -z "${PYTHON:-}" ]; then
  if [ -x "$REPO_ROOT/.venv/bin/python" ]; then
    PYTHON="$REPO_ROOT/.venv/bin/python"
  else
    PYTHON="$(command -v python3)"
  fi
fi
echo "[verify] python=$PYTHON ($($PYTHON --version 2>&1))"
export PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"

# ---- strace（PATH / STRACE_BIN / 免 root 解包版） ----
STRACE_PREFIX=()
if [ -n "${STRACE_BIN:-}" ] && [ -x "$STRACE_BIN" ]; then
  STRACE_PREFIX=("$STRACE_BIN")
  echo "[verify] strace=$STRACE_BIN (STRACE_BIN)"
elif command -v strace >/dev/null 2>&1; then
  STRACE_PREFIX=(strace)
  echo "[verify] strace=$(command -v strace)"
elif [ -x "$REPO_ROOT/.tools/strace-deb/rootfs/usr/bin/strace" ]; then
  STRACE_PREFIX=(env "LD_LIBRARY_PATH=$REPO_ROOT/.tools/strace-deb/rootfs/usr/lib/x86_64-linux-gnu" \
    "$REPO_ROOT/.tools/strace-deb/rootfs/usr/bin/strace")
  echo "[verify] strace=repo .tools 解包版"
elif [ -x /home/node/tools/strace-deb/rootfs/usr/bin/strace ]; then
  STRACE_PREFIX=(env "LD_LIBRARY_PATH=/home/node/tools/strace-deb/rootfs/usr/lib/x86_64-linux-gnu" \
    /home/node/tools/strace-deb/rootfs/usr/bin/strace)
  echo "[verify] strace=/home/node/tools 解包版"
else
  echo "[verify] 未找到 strace：将只输出应用层时间线与 /proc/判定记录证据"
fi
HAVE_STRACE=0
[ ${#STRACE_PREFIX[@]} -gt 0 ] && HAVE_STRACE=1

TRACE_SET="openat,creat,write,fsync,fdatasync,rename,renameat2,unlink,nanosleep,clock_nanosleep"

# ---- 服务进程清理（setsid 独立进程组，退出时整组回收） ----
FAIL_PID=""
SLOW_PID=""
cleanup() {
  for pid in "$FAIL_PID" "$SLOW_PID"; do
    [ -z "$pid" ] && continue
    kill -TERM "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
  done
  sleep 1
  for pid in "$FAIL_PID" "$SLOW_PID"; do
    [ -z "$pid" ] && continue
    kill -KILL "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT

wait_health() {
  local port="$1" name="$2"
  for i in $(seq 1 80); do
    if curl -fsS "http://127.0.0.1:$port/api/health" >/dev/null 2>&1; then
      echo "[verify] $name 服务就绪（${i}x0.5s, port=$port）"
      return 0
    fi
    sleep 0.5
  done
  echo "[verify] $name 服务 40s 内未就绪" >&2
  return 1
}

# ========== 1) 进程内三剧本驱动（strace） ==========
DRIVER_STRACE_LOG="$EVIDENCE_DIR/strace-publish-atomicity.log"
DRIVER_APP_LOG="$EVIDENCE_DIR/atomicity-app.log"
DRIVER_SUMMARY="$EVIDENCE_DIR/publish-atomicity-summary.json"
DRIVER_RC=0

set +e
if [ "$HAVE_STRACE" = "1" ]; then
  echo "[verify] === 步骤 1：strace 下运行发布原子性驱动 ==="
  "${STRACE_PREFIX[@]}" -f -tt -yy -s 220 -e trace="$TRACE_SET" \
      -o "$DRIVER_STRACE_LOG" \
      "$PYTHON" "$REPO_ROOT/scripts/publish_atomicity_check.py" \
      --workdir "$DRIVER_DATA" --summary "$DRIVER_SUMMARY" --slow-seconds "$SLOW_SECONDS" \
      2>&1 | tee "$DRIVER_APP_LOG"
  DRIVER_RC=${PIPESTATUS[0]}
else
  "$PYTHON" "$REPO_ROOT/scripts/publish_atomicity_check.py" \
      --workdir "$DRIVER_DATA" --summary "$DRIVER_SUMMARY" --slow-seconds "$SLOW_SECONDS" \
      2>&1 | tee "$DRIVER_APP_LOG"
  DRIVER_RC=${PIPESTATUS[0]}
fi
set -e
echo "[verify] 驱动退出码=$DRIVER_RC（0=全部断言通过）"

cp -f "$DRIVER_DATA/records.jsonl" "$EVIDENCE_DIR/publish-driver-records.jsonl" 2>/dev/null || true
cp -f "$DRIVER_DATA/recipes.json" "$EVIDENCE_DIR/publish-driver-recipes.json" 2>/dev/null || true

# ========== 2) HTTP 层：失败重试服务（fail-once） ==========
echo "[verify] === 步骤 2a：启动 fail-once HTTP 服务 port=$PORT_FAIL ==="
"$PYTHON" -m app.seed --data-dir "$FAIL_DATA" --force >/dev/null
FAIL_SERVER_LOG="$EVIDENCE_DIR/http-fail-server.log"
TORQUE_DATA_DIR="$FAIL_DATA" \
TORQUE_PORT="$PORT_FAIL" \
TORQUE_HOST="127.0.0.1" \
TORQUE_REVIEW_DELAY="0.05" \
TORQUE_RECIPE_WRITE_FAULT="fail-once" \
setsid "$PYTHON" -m app.server >"$FAIL_SERVER_LOG" 2>&1 &
FAIL_PID=$!
wait_health "$PORT_FAIL" "fail-once" || { tail -40 "$FAIL_SERVER_LOG" >&2; exit 1; }

# ========== 3) HTTP 层：慢写服务（slow，本身在 strace 下） ==========
echo "[verify] === 步骤 2b：启动 slow=$SLOW_SECONDS HTTP 服务 port=$PORT_SLOW（strace） ==="
"$PYTHON" -m app.seed --data-dir "$SLOW_DATA" --force >/dev/null
SLOW_SERVER_LOG="$EVIDENCE_DIR/http-slow-server.log"
SLOW_STRACE_LOG="$EVIDENCE_DIR/strace-http-slow-server.log"
if [ "$HAVE_STRACE" = "1" ]; then
  TORQUE_DATA_DIR="$SLOW_DATA" \
  TORQUE_PORT="$PORT_SLOW" \
  TORQUE_HOST="127.0.0.1" \
  TORQUE_REVIEW_DELAY="0.05" \
  TORQUE_RECIPE_WRITE_FAULT="slow=$SLOW_SECONDS" \
  setsid "${STRACE_PREFIX[@]}" -f -tt -yy -s 220 -e trace="$TRACE_SET" \
      -o "$SLOW_STRACE_LOG" \
      "$PYTHON" -m app.server >"$SLOW_SERVER_LOG" 2>&1 &
else
  TORQUE_DATA_DIR="$SLOW_DATA" \
  TORQUE_PORT="$PORT_SLOW" \
  TORQUE_HOST="127.0.0.1" \
  TORQUE_REVIEW_DELAY="0.05" \
  TORQUE_RECIPE_WRITE_FAULT="slow=$SLOW_SECONDS" \
  setsid "$PYTHON" -m app.server >"$SLOW_SERVER_LOG" 2>&1 &
fi
SLOW_PID=$!
wait_health "$PORT_SLOW" "slow-write" || { tail -40 "$SLOW_SERVER_LOG" >&2; exit 1; }

# ========== 4) HTTP 核对剧本 ==========
HTTP_RESULT="$EVIDENCE_DIR/http-publish-check.json"
HTTP_APP_LOG="$EVIDENCE_DIR/http-check-app.log"
HTTP_RC=0
set +e
"$PYTHON" "$REPO_ROOT/scripts/publish_http_check.py" \
    --fail-base "http://127.0.0.1:$PORT_FAIL" \
    --slow-base "http://127.0.0.1:$PORT_SLOW" \
    --slow-data "$SLOW_DATA" \
    --slow-seconds "$SLOW_SECONDS" \
    --out "$HTTP_RESULT" 2>&1 | tee "$HTTP_APP_LOG"
HTTP_RC=${PIPESTATUS[0]}
set -e
echo "[verify] HTTP 核对退出码=$HTTP_RC"

cp -f "$SLOW_DATA/records.jsonl" "$EVIDENCE_DIR/http-slow-records.jsonl" 2>/dev/null || true
cp -f "$SLOW_DATA/recipes.json" "$EVIDENCE_DIR/http-slow-recipes.json" 2>/dev/null || true
cp -f "$FAIL_DATA/records.jsonl" "$EVIDENCE_DIR/http-fail-records.jsonl" 2>/dev/null || true
cp -f "$FAIL_DATA/recipes.json" "$EVIDENCE_DIR/http-fail-recipes.json" 2>/dev/null || true

# 服务停止交给 trap；这里先给日志一点刷盘时间。
sleep 0.5

# ========== 5) strace 关键摘录 ==========
EXCERPT="$EVIDENCE_DIR/strace-publish-excerpt.txt"
{
  echo "# 配方发布原子性 · strace 关键摘录"
  echo "# 生成时间: $(date '+%Y-%m-%d %H:%M:%S %z')  strace: ${STRACE_PREFIX[*]:-未使用}"
  echo
  echo "## A. 驱动场景：慢写临时文件 -> nanosleep -> write/fsync -> rename 提交"
  if [ -f "$DRIVER_STRACE_LOG" ]; then
    grep -E '\.recipes-.*tmp\.json|rename(at2)?\(.*recipes|nanosleep|clock_nanosleep' "$DRIVER_STRACE_LOG" \
      | grep -E 'recipes|nanosleep' | head -60 || true
    echo "--- 驱动 strace 行数: $(wc -l < "$DRIVER_STRACE_LOG") ---"
  else
    echo "(无驱动 strace 日志)"
  fi
  echo
  echo "## B. 慢写 HTTP 服务：HTTP-SLOW-V1 发布窗口的写盘/替换系统调用"
  if [ -f "$SLOW_STRACE_LOG" ]; then
    grep -E 'recipes\.json|\.recipes-.*tmp\.json|rename(at2)?\(' "$SLOW_STRACE_LOG" | head -40 || true
    echo "--- 慢写服务 nanosleep/clock_nanosleep 行（注入延迟） ---"
    grep -E 'nanosleep' "$SLOW_STRACE_LOG" | head -10 || true
    echo "--- 慢写服务 strace 行数: $(wc -l < "$SLOW_STRACE_LOG") ---"
  else
    echo "(无慢写服务 strace 日志)"
  fi
  echo
  echo "## C. 应用层结论（驱动 summary 检查项）"
  if [ -f "$DRIVER_SUMMARY" ]; then
    DRIVER_SUMMARY="$DRIVER_SUMMARY" "$PYTHON" - <<'PYEOF'
import json, os, pathlib
p = pathlib.Path(os.environ["DRIVER_SUMMARY"])
d = json.loads(p.read_text(encoding="utf-8"))
print(f"all_passed={d['all_passed']} checks={d['total_checks']} failed={d['failed_checks']}")
for c in d["checks"]:
    print(f"[{'PASS' if c['ok'] else 'FAIL'}] {c['name']}")
print("publish_completion_times:")
for item in d.get("publish_completion_times", []):
    print(" ", json.dumps(item, ensure_ascii=False))
PYEOF
  fi
  echo
  echo "## D. HTTP 核对结论"
  if [ -f "$HTTP_RESULT" ]; then
    HTTP_RESULT="$HTTP_RESULT" "$PYTHON" - <<'PYEOF'
import json, os, pathlib
p = pathlib.Path(os.environ["HTTP_RESULT"])
d = json.loads(p.read_text(encoding="utf-8"))
print(f"all_passed={d['all_passed']} checks={d['total_checks']} failed={d['failed_checks']}")
for c in d["checks"]:
    print(f"[{'PASS' if c['ok'] else 'FAIL'}] {c['name']}")
PYEOF
  fi
} > "$EXCERPT"
echo "[verify] 摘录: $EXCERPT"
echo "[verify] 证据目录: $EVIDENCE_DIR"

if [ "$DRIVER_RC" = "0" ] && [ "$HTTP_RC" = "0" ]; then
  echo "[verify] RESULT=PASS"
  exit 0
fi
echo "[verify] RESULT=FAIL (driver_rc=$DRIVER_RC http_rc=$HTTP_RC)" >&2
exit 1
