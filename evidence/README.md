# 实测证据（2026-12-08，本机 Linux 6.8.0-151-generic）

本目录提交的是**整理后的关键证据**；原始 strace 大日志、服务日志和每轮运行产物在
`evidence/runs/`（已被 `.gitignore` 忽略，可用下列命令重新生成）。

| 文件 | 内容 |
| --- | --- |
| `strace-overflow-excerpt.txt` | 真实 strace 摘录：`inotify_init1`/`inotify_add_watch`、溢出事件 `read` 原始字节（wd=-1, mask=0x4000）、v2 配方 `rename`、旧进程误放行日志与结构化结论 |
| `incident-repro-summary.json` | 完整事故链复现的机器可读结论（8500 洪峰文件 / ~25510 事件 / 队列上限 16384 / 1 次 IN_Q_OVERFLOW / v2 重载 0 次 / 85.5 按 v1 误判 PASS） |
| `e2e-result.json` | `scripts/demo_e2e.sh` 的 29 项端到端核对结果（全部通过），含每一项名称、详情与最终复核状态 |
| `unittest-output.txt` | 17 个单元/集成测试输出（全部 OK，含真实 inotify 事件测试） |

重新生成：

```bash
# 1) strace 复现 inotify 溢出 + 误放行（自动附带最小溢出探针）
bash scripts/reproduce_incident.sh /tmp/torque-incident-run
# 产物在 evidence/runs/<时间戳>/：strace-incident.log、strace-overflow-probe.log、
# incident-app.log、summary.json、strace-excerpt.txt 等

# 2) 端到端业务剧本（全新临时数据目录 + 起服务 + 29 项核对）
bash scripts/demo_e2e.sh

# 3) 单元测试
.venv/bin/python -m unittest discover -s tests -v
```

Docker 方式下复现 strace 场景：

```bash
docker compose --profile repro run --rm incident-repro
```

> 说明：本次交付所在沙箱没有 Docker 守护进程（无 `docker`/`dockerd`/socket，
> 且禁止 unprivileged user namespace），因此未能在本机实际 `docker compose up`；
> 已用 Compose v2.29.7 独立二进制执行 `docker compose config` 校验编排，
> 并以仓库 venv 原生运行同一套代码完成全部功能与并发实测。详见根目录 README
> 的“实测结果”与“未完成项”。
