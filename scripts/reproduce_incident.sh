#!/usr/bin/env bash
# 在 strace 下运行 app.incident_repro，真实复现 inotify 队列溢出与误放行。
#
# 用法:
#   bash scripts/reproduce_incident.sh [场景目录]
# 环境变量:
#   PYTHON        Python 解释器（默认优先仓库 .venv/bin/python，其次 python3）
#   STRACE_BIN    strace 可执行文件（默认在 PATH 中查找 strace；
#                 若不存在但存在 /home/node/tools/strace-deb 解包版则自动使用）
#   EVIDENCE_DIR  strace 日志与汇总的存放目录（默认仓库 evidence/runs/<时间戳>）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

ROOT="${1:-/tmp/torque-incident-$$}"
TS="$(date +%Y%m%d-%H%M%S)"
EVIDENCE_DIR="${EVIDENCE_DIR:-$REPO_ROOT/evidence/runs/$TS}"
mkdir -p "$ROOT" "$EVIDENCE_DIR"

# ---- 选择 Python ----
if [ -z "${PYTHON:-}" ]; then
  if [ -x "$REPO_ROOT/.venv/bin/python" ]; then
    PYTHON="$REPO_ROOT/.venv/bin/python"
  else
    PYTHON="$(command -v python3)"
  fi
fi
echo "[repro] python: $PYTHON ($($PYTHON --version 2>&1))"

# ---- 选择 strace（无 root 环境可使用解包的 .deb 版） ----
STRACE_ARGS=()
if [ -n "${STRACE_BIN:-}" ] && [ -x "$STRACE_BIN" ]; then
  STRACE_CMD="$STRACE_BIN"
elif command -v strace >/dev/null 2>&1; then
  STRACE_CMD="$(command -v strace)"
elif [ -x /home/node/tools/strace-deb/rootfs/usr/bin/strace ]; then
  STRACE_CMD="env LD_LIBRARY_PATH=/home/node/tools/strace-deb/rootfs/usr/lib/x86_64-linux-gnu /home/node/tools/strace-deb/rootfs/usr/bin/strace"
  echo "[repro] 使用本地解包 strace（带 LD_LIBRARY_PATH）"
else
  STRACE_CMD=""
  echo "[repro] 未找到 strace，将直接运行复现（仍可在应用层看到 IN_Q_OVERFLOW）"
fi

STRACE_LOG="$EVIDENCE_DIR/strace-incident.log"
APP_LOG="$EVIDENCE_DIR/incident-app.log"
SUMMARY_COPY="$EVIDENCE_DIR/summary.json"

export PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"

# strace 只跟踪 inotify 相关调用与 read/rename；-f 跟踪生产者/监视线程。
TRACE_SET="inotify_init1,inotify_add_watch,inotify_rm_watch,read,rename,renameat2"

set +e
if [ -n "$STRACE_CMD" ]; then
  echo "[repro] strace 日志: $STRACE_LOG"
  # shellcheck disable=SC2086
  $STRACE_CMD -f -tt -yy -s 160 -e trace="$TRACE_SET" \
      -o "$STRACE_LOG" \
      "$PYTHON" -m app.incident_repro --root "$ROOT" \
      --summary "$ROOT/summary.json" 2>&1 | tee "$APP_LOG"
  RC=${PIPESTATUS[0]}
else
  "$PYTHON" -m app.incident_repro --root "$ROOT" --summary "$ROOT/summary.json" 2>&1 | tee "$APP_LOG"
  RC=${PIPESTATUS[0]}
fi
set -e

cp -f "$ROOT/summary.json" "$SUMMARY_COPY" 2>/dev/null || true
cp -f "$ROOT/repro-records.jsonl" "$EVIDENCE_DIR/repro-records.jsonl" 2>/dev/null || true
echo "[repro] 场景目录: $ROOT"
echo "[repro] 证据目录: $EVIDENCE_DIR"
echo "[repro] 应用退出码: $RC（0 = 溢出+丢通知+误放行全部复现）"

# 快速提取 strace 中最关键的系统调用证据
if [ -f "$STRACE_LOG" ]; then
  EXCERPT="$EVIDENCE_DIR/strace-excerpt.txt"
  {
    echo "# strace 关键摘录（完整日志: strace-incident.log）"
    echo "## inotify_init1 / inotify_add_watch"
    grep -E 'inotify_init1|inotify_add_watch' "$STRACE_LOG" | head -20 || true
    echo
    echo "## 换版文件 rename（v2 发布原子替换）"
    grep -E 'rename(at2)?\(' "$STRACE_LOG" | grep -E 'recipes|tmp' | head -10 || true
    echo
    echo "## 洪峰事件流（read inotify fd 的原始 inotify_event 字节）"
    grep 'anon_inode:inotify' "$STRACE_LOG" | grep -v '\\377\\377\\377\\377' | head -4 | cut -c1-260 || true
    echo
    echo "## 日志大小/行数"
    wc -l "$STRACE_LOG"
  } > "$EXCERPT"
  echo "[repro] strace 摘录: $EXCERPT"
fi

# ---- 附带：最小溢出探针，取一条完整、可直接解读的 IN_Q_OVERFLOW read 记录 ----
PROBE_LOG="$EVIDENCE_DIR/strace-overflow-probe.log"
PROBE_EXCERPT="$EVIDENCE_DIR/strace-overflow-probe-excerpt.txt"
PROBE_DIR="/tmp/torque-overflow-probe-$$"
if [ -n "$STRACE_CMD" ]; then
  echo "[repro] 运行最小溢出探针（strace）..."
  set +e
  # shellcheck disable=SC2086
  $STRACE_CMD -f -tt -e trace=inotify_init1,inotify_add_watch,read -s 256 \
      -o "$PROBE_LOG" "$PYTHON" "$REPO_ROOT/scripts/overflow_probe.py" \
      --dir "$PROBE_DIR" > "$EVIDENCE_DIR/overflow-probe-app.log" 2>&1
  PROBE_RC=$?
  set -e
  {
    echo "# 最小 inotify 队列溢出探针的 strace 关键行（完整: strace-overflow-probe.log）"
    grep -E 'inotify_init1|inotify_add_watch' "$PROBE_LOG" | head -5 || true
    echo
    echo "# IN_Q_OVERFLOW: wd=-1 => \\377\\377\\377\\377; mask=0x4000 => \\0@\\0\\0"
    grep -n '\\377\\377\\377\\377' "$PROBE_LOG" | head -5 || true
    echo
    echo "# 探针应用输出"
    cat "$EVIDENCE_DIR/overflow-probe-app.log"
  } > "$PROBE_EXCERPT"
  echo "[repro] 探针退出码=$PROBE_RC；证据: $PROBE_EXCERPT"
else
  "$PYTHON" "$REPO_ROOT/scripts/overflow_probe.py" --dir "$PROBE_DIR" 2>&1 | tee "$EVIDENCE_DIR/overflow-probe-app.log" || true
fi

exit "$RC"
