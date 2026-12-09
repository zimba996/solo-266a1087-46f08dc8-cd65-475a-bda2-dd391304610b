# 本地测量样例

这些 JSON 是扭矩检验工位上报的测量文件格式（工件号 + 实测扭矩）。
运行中的检验进程以 inotify 监视 `data/inbox/`，把下列文件复制/投递进该目录即可触发真实判定：

```bash
cp samples/W-TQ-1202-02-torque-85.5.json data/inbox/
```

| 文件 | 工件号 | 扭矩 | v1.0 [80,120] | v2.0 [90,110] |
| --- | --- | --- | --- | --- |
| `W-INC-0001-torque-85.5.json` | W-INC-0001 | 85.5 | PASS（误放行） | **FAIL** |
| `W-TQ-1202-02-torque-85.5.json` | W-TQ-1202-02 | 85.5 | PASS | **FAIL（复核名单 #1）** |
| `W-TQ-1206-02-torque-89.9.json` | W-TQ-1206-02 | 89.9 | PASS | **FAIL（差 0.1）** |
| `W-TQ-1202-04-torque-96.7.json` | W-TQ-1202-04 | 96.7 | PASS | PASS（对照） |

`scripts/reproduce_incident.sh` 会在 strace 下运行 `app.incident_repro`，
自动洪峰生成数千个 `burst-*.json` 事件并在队列溢出窗口发布 v2.0，
最后投递 `W-INC-0001` 复现误放行。
