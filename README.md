# 扭矩配方换版漏通知 · Flask 返检与复核系统

> 场景：扭矩配方从 **v1.0 宽松限值 `[80, 120] N·m`** 换版为 **v2.0 收紧限值 `[90, 110] N·m`**
> （2026-12-01 生效）。换版通知在扭矩样例洪峰中因 **inotify 队列溢出（`IN_Q_OVERFLOW`）**
> 丢失，现场旧检验进程一直按 v1.0 判定，导致一批工件被误放行。
>
> 本仓库交付：Flask 返检页、多版 JSON 配方（发布即生效、旧版与生效时刻保留）、
> 进程内复核（只看启动前已放行记录、按每条记录当时生效版号重判、暂停不影响验件、
> 显示本轮完整记录读取数）、本地样例与 **strace 真实复现 inotify 队列溢出 + 误放行**、
> Docker Compose 启动、自动化测试与端到端核对。

---

## 1. 故障链与对策

```
v2.0 配方发布（recipes.json 原子替换，产生 inotify 事件）
        │
        │  同一 inotify 实例还在接收数千个扭矩样例文件事件
        ▼
内核队列 fs.inotify.max_queued_events = 16384 被打满
        │  内核投递 IN_Q_OVERFLOW(0x4000, wd=-1) 并丢弃后续事件
        ▼
旧守护进程没收到配方变更事件 → 内存中仍是 v1.0 [80,120]
        │
        ▼
扭矩 85.5 / 89.9 / 115.2 … 落在 v1 区间但超出 v2 区间
        → 按旧限值判 PASS 并放行（误放行，共 13 个种子工件）
```

对策（本系统）：

1. **配方发布走进程内 `RecipeStore` API，立即生效**，不再依赖文件 inotify 通知，
   从结构上消除“配方通知事件丢失”这一类故障；旧版本永不覆盖，每个版本带
   `published_at` / `effective_at`。
2. **复核作为事后安全网**：在原检验进程内启动扫描，用
   `RecipeStore.version_at(记录判定时刻)` 还原“当时依法应生效的版号”，
   把“原放行但按当时配方应不合格”的工件名单列出（实际版号 / 应使用版号都附）。
3. 收件验件仍由独立 inotify 线程执行；复核线程可暂停，二者并发互不阻塞。

## 2. 进程模型（“在原进程里启动复核”的实现）

`docker compose up` 的主服务只有**一个容器、一个 Python 进程** `python -m app.server`，
进程内同时运行：

| 线程/组件 | 职责 |
| --- | --- |
| Flask（threaded） | 三个页面与 JSON API；复核启动/暂停/继续直接调用同一进程内的 `ReviewManager` |
| `InotifyLoop`（daemon 线程） | 用 ctypes 直接调 `inotify_init1/inotify_add_watch/read`，监视 `data/inbox/`；对 `IN_CLOSE_WRITE/IN_MOVED_TO` 的测量 JSON 判定并追加记录 |
| `review-scan`（daemon 线程） | 复核会话；启动时快照截止 seq，逐条比对启动前已放行记录；`threading.Event` 实现暂停点 |

三者共享同一个 `RecipeStore` 与 `RecordLog`。因此值班员在网页点“启动复核”
就是在**持有 inotify 监听器的原进程**里拉起复核；复核暂停时收件线程照常判定新件。

另外提供两个独立入口：

- `python -m app.inspector`：只跑 inotify 检验守护（无 Web）；
- `python -m app.incident_repro`：事故复现专用场景（可在 strace 下运行），
  内置一个“旧架构守护进程”——它通过 inotify 同时监视样例目录和配方目录，
  用于真实复现溢出丢通知。

## 3. 目录结构

```
/workspace
├── docker-compose.yml          # 主服务 torque-recheck + profile=repro 的 incident-repro
├── Dockerfile                  # python:3.11-slim + strace/curl，装 requirements
├── docker-entrypoint.sh        # 首次启动自动 seed（已存在种子则不覆盖）
├── requirements.txt            # 锁定为本地实测版本
├── app/
│   ├── server.py               # Flask 路由与页面
│   ├── config.py               # 环境变量配置
│   ├── timeutil.py             # 东八区 ISO-8601
│   ├── recipes.py              # 多版配方存储 / 时间线 / 原子发布
│   ├── judge.py                # 按指定版本限值判定
│   ├── records.py               # JSONL 追加日志 + 完整记录计数
│   ├── inotify_watch.py        # ctypes 原生 inotify 封装 + 事件解码
│   ├── review.py               # ReviewSession / ReviewManager（截断、重判、暂停）
│   ├── inspector.py            # InspectorRuntime：收件+判定+记录+复核（原进程运行时）
│   ├── seed.py                 # 确定性种子：2 版配方 + 37 条历史记录（13 条漏放行）
│   ├── incident_repro.py       # inotify 溢出→丢换版通知→误放行 复现剧本
│   └── templates/ + static/    # 三个中文页面 + 本地 CSS（无 CDN 依赖）
├── samples/                    # 本地测量样例 JSON（含 85.5 关键样例）
├── recipes/                    # v1.0 / v2.0 / v3.0 示例 独立 JSON 样本
├── data/                       # 运行数据（入库为种子；compose bind-mount 此目录）
│   ├── recipes.json            # 多版配方（提交的种子，2 个版本）
│   ├── records.jsonl           # 37 条完整历史判定记录（提交的种子）
│   └── inbox/                  # 投递测量文件的 inotify 监视目录
├── scripts/
│   ├── reproduce_incident.sh   # strace 包装 + 溢出探针 + 证据摘录
│   ├── overflow_probe.py       # 最小 IN_Q_OVERFLOW strace 探针
│   ├── demo_e2e.sh             # 全新临时数据起服务 + 端到端剧本
│   └── e2e_check.py            # 29 项 HTTP/并发/名单核对（纯标准库）
├── tests/                      # 17 个 unittest（配方/复核/API/真实 inotify）
└── evidence/                   # 实测证据（摘录 + 结果 JSON + 测试输出）
    ├── strace-overflow-excerpt.txt
    ├── incident-repro-summary.json
    ├── e2e-result.json
    ├── unittest-output.txt
    └── runs/                   # 原始 strace/日志（gitignore，可重新生成）
```

## 4. 快速开始

### 方式 A：Docker Compose（交付的启动方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 主服务：`torque-recheck`，端口 `8000`，健康检查 `GET /api/health`；
- `./data`  bind-mount 到 `/data`（配方、记录、复核状态、inbox 持久化在宿主机）；
- `./samples` 只读挂载到 `/samples`；
- 镜像内已安装 `strace`。复现溢出场景（一次性 profile 服务，带 `SYS_PTRACE`）：

```bash
docker compose --profile repro run --rm incident-repro
# 证据写入宿主机 ./evidence/runs/
```

### 方式 B：原生 Python（本仓库实测方式）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m app.seed --data-dir data --force   # 已随仓库提供，可跳过
.venv/bin/python -m app.server                         # 默认 0.0.0.0:8000
```

可选环境变量：`TORQUE_DATA_DIR`、`TORQUE_HOST`、`TORQUE_PORT`、
`TORQUE_REVIEW_DELAY`（复核每条候选记录的扫描间隔秒，调大可观察进度/暂停）。

### 三分钟手动体验

1. 打开 **返检判定**（`/`），点“填入漏放行样例”或输入工件号 `W-TQ-1202-02`、扭矩 `85.5`
   → 判定 **不合格 FAIL**，所用版号 **v2.0 `[90,110]`**；下方历史表可见该工件
   2026-12-02 曾被 **v1.0 判 PASS**。
2. 打开 **复核名单**（`/review`），点 **启动复核**：
   - “本轮读取的完整历史判定记录”= **37**；启动前已放行 **33**；
   - 名单 **13** 个工件，每行给出实际版号 `v1.0` 与应使用版号 `v2.0`、两套限值与偏差；
   - 可点 **暂停/继续**，观察进度冻结而收件记录仍在增加。
3. 打开 **配方版本**（`/recipes`），发布 `v3.0` 限值 `[95,105]`（留空生效时刻=立即）；
   随后 `cp samples/W-TQ-1206-02-torque-89.9.json data/inbox/`
   （或把任意 `{"workpiece_id":"X","torque_nm":92.0}` 写入 `data/inbox/`）
   → inotify 线程按 **v3.0** 判定（92 < 95 → FAIL）。

## 5. 页面与 API

| 页面/接口 | 说明 |
| --- | --- |
| `GET /` | 返检页：工件号 + 实测扭矩 → 判定、所用版号、限值、生效时刻、同工件历史 |
| `GET /review` | 复核台：状态/进度、完整记录读取数、统计卡、13 行名单、最近记录 |
| `GET /recipes` | 版本时间线 + 发布表单 + 原始 JSON |
| `GET /api/health` | 进程状态、inotify 统计（事件数/溢出数/存活）、当前配方、复核状态 |
| `GET /api/recipes` | 配方时间线与当前版本 |
| `POST /api/recipes/publish` | `{version,min_nm,max_nm,target_nm?,effective_at?(ISO),note?}`；校验后追加落盘并立即生效；重复版本/非法限值返回 400 |
| `POST /api/recheck` | `{workpiece_id,torque_nm}` → 按当前生效配方判定，追加 `source=recheck-page` 记录，附历史 |
| `GET /api/records?limit=&workpiece_id=` | 历史判定记录（JSONL） |
| `GET /api/review/status` | 本轮复核完整状态（含 findings 与计数） |
| `POST /api/review/start` / `pause` / `resume` | 在原进程内控制复核 |

## 6. 关键规则的实现口径

- **版本选择**：`version_at(t)` = `effective_at <= t` 的最新版本（闭区间限值，边界合格）。
  种子中 v1.0 生效于 `2026-11-01T08:00+08:00`，v2.0 生效于 `2026-12-01T08:00+08:00`。
- **复核截断**：`start()` 读取日志、取当时最大 `seq` 为 `cutoff_seq`，只扫描
  `seq <= cutoff_seq` 且 `verdict == "PASS"` 的记录；复核期间新追加的记录（含页面返检、
  inotify 新件）一律不进入本轮。状态里暴露 `cutoff_seq/cutoff_at` 供核对。
- **名单口径**：原记录 PASS 且用**该记录 `ts` 当时应生效的版本**重判为 FAIL 才入选；
  每行含 `actual_version`（记录里实际使用版号）与 `should_version`（时间线还原版号）。
  因此 2026-11 月（v2 生效前）扭矩 84.0/81.5/119.2 的对照工件**不会**上榜；
  事后发布 v3.0 也不会改变历史记录的应判定。
- **完整记录计数**：JSONL 逐行 `json.loads` 且必需字段齐全才算一条完整记录；
  损坏/截断行计入不完整并跳过。页面大数字绑定 `complete_records_read`。
- **暂停语义**：复核循环每条候选前在 `pause_event.wait()` 阻塞；暂停只影响扫描线程。
  检验线程、Flask 均不受影响（e2e 实测暂停期间 inotify 新件照常入库）。

## 7. strace 复现 inotify 队列溢出与误放行（已实测）

```bash
bash scripts/reproduce_incident.sh /tmp/torque-incident-run
```

脚本做的事：

1. 选 Python（优先 `.venv`）与 strace（PATH 中的 `strace`，或本机免 root 解包的
   `/home/node/tools/strace-deb/rootfs/usr/bin/strace`，自动带 `LD_LIBRARY_PATH`）；
2. 在 `strace -f -tt -e trace=inotify_init1,inotify_add_watch,read,rename,renameat2`
   下运行 `app.incident_repro`；
3. 场景内先写 v1 配方并对 `inbox/` 与配方目录加同一个 inotify 实例的两个 watch；
4. 用 drain 闸门让“旧进程”在洪峰窗口停止 `read`（模拟被样例洪峰拖死），
   高速写 **8500** 个 `burst-*.json`（约 **25510** 个事件，队列上限 **16384**）；
5. 队列饱和后执行 v2.0 原子发布（临时文件 + `rename`）——换版事件随洪峰事件被内核丢弃；
6. 恢复排空，观察到 `IN_Q_OVERFLOW`；投放关键样例 `W-INC-0001`（85.5 N·m）；
7. 旧进程内存仍为 v1.0 → 判 **PASS（误放行）**；按 v2.0 `[90,110]` 应 **FAIL**；
8. 额外运行 `scripts/overflow_probe.py` 取得一条干净的溢出系统调用行，并汇总证据到
   `evidence/runs/<时间戳>/`，整理后的摘录见 `evidence/strace-overflow-excerpt.txt`。

本次真实运行结果（`evidence/incident-repro-summary.json`）：

```
generated_burst_files=8500  estimated_events≈25510  max_queued_events=16384
watcher_events_received=16392  inotify_overflow_events=1
recipe_v2_reload_count=0  recipe_version_in_memory_at_end=v1.0
W-INC-0001 torque=85.5: actual=v1.0 PASS [80,120]  should=v2.0 FAIL [90,110]
RESULT=PASS
```

strace 抓到的溢出事件原始字节（探针，`read` 返回 208 字节，尾部 16 字节即溢出事件）：

```
read(3, "...probe-04095.json ... \377\377\377\377\0@\0\0\0\0\0\0\0\0\0\0", 65536) = 208
                          └ wd=-1 ┘ └ mask=0x00004000=IN_Q_OVERFLOW ┘
探针解析: ff ff ff ff 00 40 00 00 00 00 00 00 00 00 00 00
```

## 8. 实测结果汇总（交付前已执行）

| 验证 | 命令 | 结果 |
| --- | --- | --- |
| 单元/集成测试 | `.venv/bin/python -m unittest discover -s tests -v` | **17/17 OK**（8.3s），含真实 inotify 收发、配方时间线、复核 13 条名单、启动后记录截断、暂停冻结、Flask API |
| 事故复现 + strace | `bash scripts/reproduce_incident.sh` | **RESULT=PASS / 退出码 0**：真实 `IN_Q_OVERFLOW`、v2 通知 0 次重载、85.5 误放行复现 |
| 端到端业务剧本 | `bash scripts/demo_e2e.sh` | **29/29 PASS**（`evidence/e2e-result.json`） |
| 默认数据目录冒烟 | 原生 `python -m app.server`（`./data`）+ HTTP/inotify | 返检 85.5→FAIL/v2；复核 read=38/cutoff=38/名单 13；复制样例到 `data/inbox` → seq39 按 v2 判 FAIL（source=inotify） |
| Compose 编排校验 | `docker-compose v2.29.7 config` | 默认仅 `torque-recheck`；`--profile repro` 渲染 `incident-repro`（SYS_PTRACE/seccomp=unconfined）；YAML 与构建上下文 OK |
| 静态检查 | `compileall` / `bash -n` | 全部通过；`/static/app.css` 200 |

端到端 29 项中与题目直接相关的关键断言（全部通过）：

- **漏报返检**：`W-TQ-1202-02 / 85.5` 返检 → `FAIL @ v2.0 [90,110]`，且历史含
  `seq12 v1.0 PASS`；
- **暂停语义**：复核跑到 evaluated≥2 后暂停，0.7s+0.9s 两次采样计数 `2 → 2` 冻结；
  暂停期间发布 v3.0 `[95,105]` 后，inotify 投递 `W-LIVE-V3-LOW=92.0` →
  `FAIL @ v3.0`、`W-LIVE-V3-OK=100.0` → `PASS @ v3.0`；页面 API 录入 92.0 同样 → `FAIL @ v3.0`
  （即“复核中换版验件，新件按检验时生效配方”）；
- **复核口径**：恢复后完成，`complete_records_read=37`、`cutoff_seq=37`、
  `released_before_cutoff=33`、名单恰好 13 个且 ID 与预期集合完全相等、
  每条 `actual_version=v1.0 / should_version=v2.0`；v2 生效前对照组
  `W-TQ-1105-01/W-TQ-1106-01/W-TQ-1115-01` 均不在名单；
- 服务内 inotify 监听器存活并处理了投递文件。

种子数据的 13 个预期漏放行工件：
`W-TQ-1202-02, W-TQ-1202-03, W-TQ-1203-01, W-TQ-1203-03, W-TQ-1204-02, W-TQ-1204-04,
W-TQ-1205-02, W-TQ-1205-03, W-TQ-1206-02, W-TQ-1206-04, W-TQ-1207-02, W-TQ-1207-03, W-TQ-1207-05`。

## 9. 测试

```bash
.venv/bin/python -m unittest discover -s tests -v
```

- `test_recipes.py`：时间线选版、发布持久化/即时生效、重复版本与非法限值、未来生效；
- `test_review.py`：13 条名单精确匹配、计数、启动后追加记录被截断、暂停冻结且入库照常；
- `test_api.py`：三个页面、返检、发布即生效、复核 API 全流程；
- `test_inotify.py`：ctypes 原生 watcher 收到真实 `IN_CLOSE_WRITE`。

## 10. 未完成项 / 限制（如实说明）

1. **本沙箱无 Docker 守护进程**（无 `docker`/`dockerd`/socket，无 root，
   且 `unshare -U` 被拒），因此**没有在本机真正执行 `docker compose up --build`**。
   已用 Compose v2.29.7 二进制完成 `config` 校验，并用同一 Python 3.11.2 环境
   原生运行同一套代码完成全部功能/并发/复现实测；Dockerfile 步骤（apt 装 strace/curl、
   pip 装锁定依赖）未经真实 `docker build` 验证。在具备 Docker 的环境执行
   `docker compose up --build` 即可按第 4 节使用（构建需能访问 PyPI 与 Debian 源）。
2. 本机 strace 是免 root 从 Debian 包解包的 6.1（依赖本地 `LD_LIBRARY_PATH` 的
   libunwind）；容器镜像内由 Dockerfile 用 apt 安装标准 strace，脚本两种方式都支持。
3. 溢出复现用“消费端停止 read 的闸门 + 8500 个本地生成样例文件”来确定性制造
   队列饱和窗口；这是对**真实内核 inotify 队列溢出**的真实 syscall 复现
   （strace 与内核 `IN_Q_OVERFLOW` 均为实证），但洪峰流量是合成的，非真实产线报文；
   未修改 `fs.inotify.max_queued_events`（非 root，默认 16384 已足够溢出）。
4. 面向演示与值班场景，使用 Flask 内置 threaded server，**未加认证/鉴权/审计登录**，
   也未用 gunicorn；生产部署应加 WSGI 服务器、反向代理、权限与 HTTPS。
5. 未对接真实扭矩枪/PLC；测量输入为 JSON 文件、表单与 HTTP API 三种等价入口。
6. `RecordLog.read_complete()` 当前全量读入日志（种子 37 条、演示规模无压力）；
   若历史记录达百万级，复核应改为按 seq 流式分批扫描（复核框架已按候选列表逐条理，
   替换快照来源即可）。
7. 按约定**未创建 git commit**；全部交付物在工作区未提交状态，`.venv/`、
   `evidence/runs/`、`data/review_state.json`、`__pycache__` 已由 `.gitignore` 排除。
8. 种子配方日期锚定叙事时间线（v2 于 2026-12-01 生效，主机时钟为 2026-12-08）；
   若在时钟早于 2026-12-01 的机器上直接用提交的 `data/`，“当前版本”会是 v1.0；
   正式使用时通过配方页发布真实版本即可。

## 11. 交付核对

交付前已核对：`app/` 全部模块编译通过；17 个测试通过；29 项 e2e 通过；
strace 复现 PASS；默认 `data/` 冒烟后已用 `app.seed --force` 重置为纯净种子
（`data/records.jsonl` 仍为 37 条、`data/recipes.json` 仍为 v1/v2 两版，
无 `review_state.json`、`inbox/` 仅剩 `.gitkeep`）；Compose YAML 通过 v2 config 校验；
证据文件均来自本轮真实运行。
