# 实测证据（2026-12-08 首轮事故复现；2026-12-09 配方发布原子性修复核对）

本目录提交的是**整理后的关键证据**；原始 strace 大日志、服务日志和每轮运行产物在
`evidence/runs/`（已被 `.gitignore` 忽略，可用下列命令重新生成）。

| 文件 | 内容 |
| --- | --- |
| `strace-overflow-excerpt.txt` | 首轮：真实 strace 摘录：`inotify_init1`/`inotify_add_watch`、溢出事件 `read` 原始字节（wd=-1, mask=0x4000）、v2 配方 `rename`、旧进程误放行日志与结构化结论 |
| `incident-repro-summary.json` | 首轮：完整事故链复现的机器可读结论（8500 洪峰文件 / ~25510 事件 / 队列上限 16384 / 1 次 IN_Q_OVERFLOW / v2 重载 0 次 / 85.5 按 v1 误判 PASS） |
| `e2e-result.json` | 首轮 `scripts/demo_e2e.sh` 的 29 项端到端核对结果（全部通过），含每一项名称、详情与最终复核状态；2026-12-09 修复后已重跑 29/29（`runs/e2e-20261209-013551/`） |
| `unittest-output.txt` | 首轮 17 个单元/集成测试输出（全部 OK，含真实 inotify 事件测试） |
| `publish-atomicity-summary.json` | **本轮**：配方发布提交协议三剧本 21 项断言全过；含每笔发布毫秒级请求/完成时刻、慢写窗口每条判定所用版号、并发两版的新解释器重启校验 |
| `publish-atomicity-http-check.json` | **本轮**：对真实 Flask 服务的 19 项 HTTP 核对（fail-once 500→同版号重试 200；slow=3s 窗口网页+inbox 均用 v2.0） |
| `publish-atomicity-strace-excerpt.txt` | **本轮**：strace 关键时间线——慢写临时文件 `openat→clock_nanosleep(3s)→write→fsync→rename`、失败尝试的 `unlink` 清理、两笔并发发布的 PID 与完成顺序、HTTP 慢写服务线程 |
| `publish-atomicity-records-correlation.txt` | **本轮**：发布完成时刻与 `records.jsonl` 判定记录（seq/入口/版号/结论）的逐项对照 |
| `publish-fix-unittest-output.txt` | **本轮**：修复后全套 27 个 unittest 输出（27/27 OK，含新增 `tests/test_publish_atomicity.py` 10 例） |

重新生成：

```bash
# 0) 配方发布原子性核对（本轮新增；自动选 strace，产物在 evidence/runs/publish-atomicity-<时间戳>/）
bash scripts/verify_publish_atomicity.sh
# Docker 方式（镜像内含 strace，带 SYS_PTRACE）：
docker compose --profile publish-check run --rm publish-check

# 1) strace 复现 inotify 溢出 + 误放行（自动附带最小溢出探针）
bash scripts/reproduce_incident.sh /tmp/torque-incident-run
# 产物在 evidence/runs/<时间戳>/：strace-incident.log、strace-overflow-probe.log、
# incident-app.log、summary.json、strace-excerpt.txt 等

# 2) 端到端业务剧本（全新临时数据目录 + 起服务 + 29 项核对）
bash scripts/demo_e2e.sh

# 3) 单元测试
.venv/bin/python -m unittest discover -s tests -v
```

Docker 方式下复现首轮 strace 场景：

```bash
docker compose --profile repro run --rm incident-repro
```

> 说明：两轮交付所在沙箱均无 Docker 守护进程（无 `docker`/`dockerd`/socket，
> 无 root），因此未在本机实际 `docker compose up` / `run`；已用 Compose v2.29.7
> 独立二进制执行 `docker compose config` 校验全部 profile，并用仓库 Python 3.11.2
> 原生运行同一套代码完成全部功能、并发与 strace 实测（本轮 strace 为免 root 从
> Debian bookworm 解包的 6.1 + libunwind8，经 `STRACE_BIN` 启动器接入脚本）。
> 详见根目录 README 第 8、9、11、12 节的“实测结果”与“未完成项”。
