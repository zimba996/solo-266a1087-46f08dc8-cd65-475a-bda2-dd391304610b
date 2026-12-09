#!/usr/bin/env bash
# 容器入口：确保数据目录与种子配方/记录存在（bind mount 了仓库 ./data 时
# 通常已有提交的种子文件，--if-missing 不会覆盖），然后执行主命令。
set -euo pipefail

DATA_DIR="${TORQUE_DATA_DIR:-/data}"
mkdir -p "$DATA_DIR/inbox"

if [ ! -f "$DATA_DIR/recipes.json" ] || [ ! -f "$DATA_DIR/records.jsonl" ]; then
  echo "[entrypoint] 未发现种子数据，执行 seed ..."
  python -m app.seed --data-dir "$DATA_DIR"
fi

exec "$@"
