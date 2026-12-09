# 扭矩配方换版漏通知 · Flask 返检与复核系统

> 场景：扭矩配方从 **v1.0 宽松限值 `[80, 120] N·m`** 换版为 **v2.0 收紧限值 `[90, 110] N·m`**
> （2026-12-01 生效）。换版通知在扭矩样例洪峰中因 **inotify 队列溢出（`IN_Q_OVERFLOW`）**
> 丢失，现场旧检验进程一直按 v1.0 判定，导致一批工件被误放行。
>
> 本仓库交付：Flask 返检页、多版 JSON 配方（**发布采用“先原子写盘、写盘成功后才切换现行版”的提交协议**：
> 慢写在途仍按上一已发布版验件、写失败不改现行版/版本列表且可同版号重试、并发发布两版重启可查）、
> 进程内复核（只看启动前已放行记录、按每条记录当时生效版号重判、暂停不影响验件、
> 显示本轮完整记录读取数）、本地样例与 **strace 真实复现 inotify 队列溢出 + 误放行**、
> 配方慢写/写失败/并发发布的 **strace + 判定记录核对剧本**、
> Docker Compose 启动、自动化测试与端到端核对。

---

## 1. 故障链与对策

### 1.1 原始事故：inotify 换版通知丢失（第 7 节复现）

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

### 1.2 本轮修复的第二类缺陷：发布本身的提交原子性

旧 `RecipeStore.publish` 先把新版本追加进进程内列表、再执行磁盘写：

```
with lock:
    self._versions.append(new)      # ← 新限值先在内存“生效”
    self._atomic_write_locked()      # ← 慢写未返回 / 写失败都发生在之后
```

由此产生题目所述问题：写盘尚未返回时，网页录入与 inbox 测量已按这份
**还没保存的限值**判定；写盘失败后异常外抛，但幻影版本留在内存，现行版与
版本列表被污染，且同一版号重试会报“版本号已存在”。

对策（本仓库当前实现，详见第 8 节实测）：

1. **发布走进程内 `RecipeStore` API，并以“写盘成功”为唯一提交点**，
   不再依赖文件 inotify 通知；写盘用临时文件 + `fsync` + `os.replace` +
   目录 `fsync` 原子替换。候选全集先写盘，`rename` 成功后才把新版本引用
   切换进 `_versions`；写失败路径从不修改已提交列表并清理临时文件。
2. **两把锁分离**：`_lock` 只在切换版本引用时短暂持有（验件查询不做磁盘 I/O）；
   `_publish_lock` 串行化发布的“构造候选 → 写盘 → 提交”。因此慢写窗口内
   `current()` 立即返回**上一个已成功发布的版本**，网页与 inotify 判定照常完成；
   两笔不同版号并发发布依次写完整快照，都成功后重启两版均可查到。
3. **写失败对页面是明确的失败**：API 返回 500 结构化 JSON（中文原因 +
   `current_version` + `retry_same_version`），配方页红框提示并保留表单，
   故障解除后在同一进程用同一版号重试，成功即用于新件。
4. **复核作为事后安全网**：在原检验进程内启动扫描，用
   `RecipeStore.version_at(记录判定时刻)` 还原“当时依法应生效的版号”，
   把“原放行但按当时配方应不合格”的工件名单列出（实际版号 / 应使用版号都附）。
5. 收件验件仍由独立 inotify 线程执行；复核线程可暂停，二者并发互不阻塞。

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
├── docker-compose.yml          # 主服务 torque-recheck；profile=repro 事故复现；profile=publish-check 发布原子性核对
├── Dockerfile                  # python:3.11-slim + strace/curl，装 requirements
├── docker-entrypoint.sh        # 首次启动自动 seed（已存在种子则不覆盖）
├── requirements.txt            # 锁定为本地实测版本
├── app/
│   ├── server.py               # Flask 路由与页面（发布写盘失败 -> 500 结构化 JSON）
│   ├── config.py               # 环境变量配置
│   ├── timeutil.py             # 东八区 ISO-8601
│   ├── recipes.py              # 多版配方存储 / 时间线 / “写盘成功才提交”的原子发布 + 故障注入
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
│   ├── reproduce_incident.sh   # strace 包装 + 溢出探针 + 证据摘录（旧事故）
│   ├── overflow_probe.py       # 最小 IN_Q_OVERFLOW strace 探针
│   ├── verify_publish_atomicity.sh  # 本轮：strace + 三剧本驱动 + 双 HTTP 服务一键核对
│   ├── publish_atomicity_check.py   # 慢写验件/写失败同版号重试/并发重启 驱动
│   ├── publish_http_check.py   # 真实 Flask 服务的失败重试 + 慢写窗口 HTTP 核对
│   ├── demo_e2e.sh             # 全新临时数据起服务 + 29 项端到端剧本
│   └── e2e_check.py            # 29 项 HTTP/并发/名单核对（纯标准库）
├── tests/                      # 27 个 unittest（新增 test_publish_atomicity.py 10 个提交协议用例）
└── evidence/                   # 实测证据（摘录 + 结果 JSON + 测试输出）
    ├── strace-overflow-excerpt.txt / incident-repro-summary.json / e2e-result.json
    ├── publish-atomicity-summary.json            # 本轮三剧本 21 项断言 + 发布完成时刻
    ├── publish-atomicity-http-check.json          # 本轮 HTTP 19 项断言
    ├── publish-atomicity-strace-excerpt.txt      # 本轮 strace 系统调用时间线摘录
    ├── publish-atomicity-records-correlation.txt # 发布时刻 ↔ 窗口判定版号对照
    ├── publish-fix-unittest-output.txt           # 27/27 测试输出
    └── runs/                   # 原始 strace/日志/每轮产物（gitignore，可重新生成）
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

- 配方发布提交协议核对（慢写窗口验件 / 写失败同版号重试 / 两笔并发发布重启可查，
  自动在 strace 下跑驱动与两个故障注入服务）：

```bash
docker compose --profile publish-check run --rm publish-check
# 产物写入宿主机 ./evidence/runs/publish-atomicity/
```

主服务也可直接用故障环境变量体验慢写/写失败（默认空 = 正常写盘）：

```bash
TORQUE_RECIPE_WRITE_FAULT=slow=3 docker compose up        # 每次配方写盘注入 3s 慢写
TORQUE_RECIPE_WRITE_FAULT=fail-once docker compose up     # 第一次发布写盘失败，同版号再试即成功
```

### 方式 B：原生 Python（本仓库实测方式）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m app.seed --data-dir data --force   # 已随仓库提供，可跳过
.venv/bin/python -m app.server                         # 默认 0.0.0.0:8000
```

可选环境变量：`TORQUE_DATA_DIR`、`TORQUE_HOST`、`TORQUE_PORT`、
`TORQUE_REVIEW_DELAY`（复核每条候选记录的扫描间隔秒，调大可观察进度/暂停）、
`TORQUE_RECIPE_WRITE_FAULT`（配方写盘故障注入，仅演练/自测：
`slow=<秒>`、`fail`、`fail-once`、`fail-times=<n>`；不设置即正常写盘）。

一键核对本轮修复（自动收集 strace、summary 与判定记录）：

```bash
bash scripts/verify_publish_atomicity.sh
# 可用 PYTHON=/path/to/python、STRACE_BIN=/path/to/strace 覆盖解释器与 strace
```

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
| `POST /api/recipes/publish` | `{version,min_nm,max_nm,target_nm?,effective_at?(ISO),note?}`；校验后构造候选全集并**原子写盘，写盘成功才提交内存并立即生效**；重复版本/非法限值返回 400；写盘失败返回 500 `{ok:false,error,current_version,retry_same_version}` 且现行版/列表不变，可用同一版号重试 |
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

## 8. 配方发布提交协议修复：写盘成功才生效（2026-12-09 本轮）

### 8.1 缺陷与修复要点

缺陷根因：旧 `publish()` 在持锁后**先改内存列表、后写盘**，使“发布可见”早于
“持久化成功”。修复后的提交协议（`app/recipes.py`）：

1. 校验通过后构造候选全集 `candidate = 已提交版本 + 新版本`（按 `effective_at` 排序），
   只暂存到 `_pending_versions`；
2. `_atomic_write_locked()` 把**候选全集**写到同目录临时文件，`flush + fsync` 后
   `os.replace` 原子替换 `recipes.json`，并 best-effort `fsync` 父目录；
3. 只有写盘成功返回后，才在 `_lock` 内执行 `self._versions = candidate`
   （引用原子切换）——这就是发布提交点；
4. 任一步失败：`_versions` 从未被修改，`_pending_versions` 清空，临时文件
   `unlink`，异常原样抛出（写盘错误为 `OSError` 子类 `RecipeWriteError`）；
   同版号的重复检查只看已提交版本，因此故障解除后可在**同一进程用同一版号重试**；
5. 并发控制：新增 `_publish_lock`（普通 `Lock`）串行化每笔发布的
   “重复检查 + 候选构造 + 写盘 + 提交”；读者路径只用 `_lock`（RLock）且临界区
   不含磁盘 I/O。慢写期间 `current()/version_at()` 不被阻塞，看到的始终是
   最后一个已提交全集；两笔不同版号并发时后一笔基于前一笔已提交全集写完整快照，
   不会互相覆盖。

HTTP 与页面配套（`app/server.py`、`app/templates/recipes.html`、`app/static/app.css`）：

- 输入/重复版本/时间格式错误仍返回 **400**；写盘 `OSError` 返回 **500**
  `{ok:false, error, current_version, failed_version, retry_same_version:true}`，
  服务端 `app.logger.warning` 留日志；
- 配方页失败时显示红色告警框（中文原因含现行版号与同版号重试指引）和琥珀色
  重试提示，表单内容保留、时间线自动重拉；按钮在请求期间显示“发布中（正在写盘…）”；
  成功提示改为“写盘成功并…生效”。页面说明文案同步为新提交协议；
- 故障注入钩子（**默认关闭，仅演练/自测**）：环境变量
  `TORQUE_RECIPE_WRITE_FAULT=slow=<秒>|fail|fail-once|fail-times=<n>`，
  或代码中 `store.write_fault = hook(event)` / `WriteFault.from_spec(...)`。
  钩子在临时文件已创建、内容写入前触发一次：`slow` 阻塞写盘调用，`fail*` 抛 `EIO`。

### 8.2 一键核对脚本与证据

```bash
bash scripts/verify_publish_atomicity.sh
# 可选：PYTHON=/usr/bin/python3 STRACE_BIN=/path/to/strace-wrap SLOW_SECONDS=3
# Docker：docker compose --profile publish-check run --rm publish-check
```

脚本在 `strace -f -tt`（跟踪 openat/write/fsync/rename/unlink/nanosleep）下运行
`scripts/publish_atomicity_check.py` 三剧本驱动，再起两个真实 Flask 服务运行
`scripts/publish_http_check.py`（fail-once 服务 + slow=3s 且自身被 strace 跟踪的服务），
产物在 `evidence/runs/publish-atomicity-<时间戳>/`；整理后的关键证据在
`evidence/publish-atomicity-*.json|txt` 与 `evidence/publish-fix-unittest-output.txt`。

### 8.3 本轮实测结果（2026-12-09，Python 3.11.2 / Debian 12 / strace 6.1 解包版）

**自动化：新增 `tests/test_publish_atomicity.py` 10 个用例；全套 27/27 OK（8.69s，
输出存 `evidence/publish-fix-unittest-output.txt`）；原 `scripts/demo_e2e.sh`
29/29 仍全部通过（`evidence/runs/e2e-20261209-013551/`）；核对驱动 21/21、
HTTP 剧本 19/19；`docker-compose v2.29.7 config` 默认与
`--profile repro --profile publish-check` 均 rc=0。**

**剧本 S1 — 慢写窗口验件用旧版（v3.0 `[95,105]`，注入 3.0s）。**
发布完成时刻 `2026-12-09T09:33:30.868+08:00`（请求 27.863，耗时 3005.5ms）。
strace（驱动进程 PID 399，时间为容器 UTC）：

```
01:33:27.864117 openat(.../driver-data/.recipes-hsg_l5za.tmp.json, O_RDWR|O_CREAT|O_EXCL...) = 4
01:33:27.864718 clock_nanosleep(...)                       # 注入慢写 3.0s
01:33:30.864742 <... clock_nanosleep resumed> = 0
01:33:30.865020 write(4, "{ ... versions:[v1.0,v2.0,v3.0] ...", 1148) = 1148
01:33:30.865184 fsync(4) = 0
01:33:30.867153 rename(".recipes-hsg_l5za.tmp.json", "recipes.json") = 0   # 提交点
```

等待窗口内判定记录（`publish-driver-records.jsonl`）：

| seq | 时刻(+08) | 入口 | 工件 | 扭矩 | 实际版号 | 判定 |
| --- | --- | --- | --- | --- | --- | --- |
| 38 | 09:33:28 | 网页 API（`runtime.ingest`） | W-PUBWAIT-WEB-92 | 92.0 | **v2.0** | PASS（92∈[90,110]；若用候选 v3 `[95,105]` 应为 FAIL） |
| 39 | 09:33:28 | inotify 收件 | W-PUBWAIT-INBOX-92 | 92.0 | **v2.0** | PASS |
| 40 | 09:33:28 | 网页 API | W-PUBWAIT-WEB-100 | 100.0 | **v2.0** | PASS |
| 41 | 09:33:30 | 发布完成后 | W-PUBAFTER-V3-92 | 92.0 | **v3.0** | **FAIL** |

窗口期间另由 `/proc/self/fd` 拍到发布线程仍打开着 `.recipes-*.tmp.json`（fd 4），
磁盘正式 `recipes.json` 版本仍为 `[v1.0, v2.0]`——strace、/proc、判定记录三者互证。

**剧本 S2 — 写失败不改状态，同一版号原进程重试成功（v4.0 `[96,104]`）。**
持续故障钩子下首次发布在 `09:33:30.876` 抛 `RecipeWriteError: [Errno 5] …（规格 fail）`
（strace：`openat` 临时文件 30.875751 → 钩子抛错 → `unlink` 临时文件 30.876250）；
随后内存与磁盘版本序列均仍为 `[v1.0, v2.0, v3.0]`、现行版 v3.0、无临时文件残留；
失败窗口 seq42 `W-FAIL-AFTER-V3-95.5 / 95.5` 按 **v3.0 `[95,105]` 判 PASS**
（若幻影 v4 已生效，95.5 落在 `[96,104]` 外会被误拦截）。撤掉钩子后**同一版号 v4.0**
在同一进程 4.4ms 重试成功（strace rename 30.882942），完成时刻 `09:33:30.884+08:00`；
seq43 `W-RETRY-V4-95.5 / 95.5` 随即按 **v4.0 判 FAIL**。`fail-once` 规格下不换配置
直接重试也成功（单元测试覆盖）。

**剧本 S3 — 两笔不同版号并发发布都成功，重启后两版可查。**
v5.0 `[94,106]` 与 v6.0 `[97,103]` 经 Barrier 同刻请求
（`requested_at` 均为 `2026-12-09T09:33:30.891+08:00`），各注入 1.2s 慢写以拉开等待窗口：

| 发布 | 完成时刻(+08) | 耗时 | strace rename 时刻(UTC) | 结果 |
| --- | --- | --- | --- | --- |
| v6.0（先拿到发布锁，PID 401） | 09:33:32.099 | 1208.3ms | 01:33:32.096722 | ok，write 1723B |
| v5.0（等锁 + 自身写盘，PID 400） | 09:33:33.305 | 2413.7ms | 01:33:33.303257 | ok，write 2001B |

等待窗口内第三个线程持续录入 100.0：seq44–47 使用当时现行的 **v4.0**，
v6 提交后的 seq48–50 使用 **v6.0**——没有任何一条判定用到尚未提交的候选。
发布结束后另起**新 Python 解释器** `RecipeStore(path)` 模拟重启，加载到
`v1.0/v2.0/v3.0/v4.0/v6.0/v5.0` 六版（并发版 `effective_at` 带微秒，排序允许 v6 在 v5 前），
v5/v6 限值分别为 `[94,106]`、`[97,103]`，与发布内容一致。

**HTTP/原网页层核对（`http-publish-check.json`，19/19）。**

- fail-once 服务（端口 8012）：首次 `POST /api/recipes/publish {version: HTTP-FAIL-V1,[96,104]}`
  → **HTTP 500**，响应 `ok=false`、错误文案含“配方写盘失败…现行版本仍为 v2.0…用版本号
  HTTP-FAIL-V1 重试”、`current_version=v2.0`、`retry_same_version=true`；
  `GET /api/recipes` 仍只有 v1/v2；seq38 `95.5` 经 `/api/recheck` 按 **v2.0 PASS**；
  故障耗尽后**同一版号**重试 → **200**（5.3ms），seq39 `95.5` 按 **HTTP-FAIL-V1 判 FAIL**；
  再发同版号 → 400。`GET /recipes` 返回原网页且含 `publish-error` 容器与新协议文案。
- slow=3s 服务（端口 8013，服务进程整体在 strace 下，日志 `strace-http-slow-server.log`）：
  后台发布 `HTTP-SLOW-V1 [95,105]` 客户端耗时 **3012.1ms**；strace 中 Flask 工作线程
  PID 438 `openat` 临时文件 `01:33:34.910597` → `clock_nanosleep` 3s
  （34.911079→37.911292）→ `write` 1125B → `fsync` → `rename` `01:33:37.915410`。
  窗口内网页录入 `W-HTTP-SLOW-WEB-92`（HTTP 往返判定 8.0ms，seq38）与投递
  `data/inbox/W-HTTP-SLOW-INBOX-92.json`（inotify 213.3ms 内处理，seq39）及
  `W-HTTP-SLOW-WEB-100`（seq40）**全部使用 v2.0 PASS**；发布返回后 seq41
  `W-HTTP-SLOW-AFTER-92` → **HTTP-SLOW-V1 FAIL**，时间线为 `[v1.0, v2.0, HTTP-SLOW-V1]`。

> 说明：本轮所有故障均为显式注入的本地样例（环境变量/测试钩子），不对默认运行生效；
> 证据目录 `evidence/runs/publish-atomicity-20261209-013327/` 保留完整 strace 原始日志、
> 两个服务日志、HTTP JSON、判定 JSONL 与最终配方文件；`evidence/publish-atomicity-records-correlation.txt`
> 是发布时刻与窗口版号的逐项对照。

## 9. 实测结果汇总（交付前已执行）

| 验证 | 命令 | 结果 |
| --- | --- | --- |
| 单元/集成测试（本轮） | `PYTHONPATH=. python3 -m unittest discover -s tests -v` | **27/27 OK**（8.69s，输出存 `evidence/publish-fix-unittest-output.txt`）：原 17 个 + 新增提交协议 10 个（慢写窗口选版、失败不改状态、同版号重试、进程内与 HTTP 并发持久化、HTTP 500 契约） |
| 发布原子性三剧本 + HTTP 核对（本轮） | `bash scripts/verify_publish_atomicity.sh` | **驱动 21/21、HTTP 19/19、退出码 0**；strace + /proc + 判定记录互证；两笔并发发布完成时刻与窗口版号见第 8.3 节与 `evidence/publish-atomicity-summary.json` |
| 事故复现 + strace | `bash scripts/reproduce_incident.sh` | 上一轮 **RESULT=PASS / 退出码 0**：真实 `IN_Q_OVERFLOW`、v2 通知 0 次重载、85.5 误放行复现（脚本与证据保留，本轮未改动其代码路径） |
| 端到端业务剧本 | `bash scripts/demo_e2e.sh` | 本轮修复后重跑 **29/29 PASS**（`evidence/runs/e2e-20261209-013551/e2e-result.json`；历史整理件 `evidence/e2e-result.json`） |
| 默认数据目录冒烟 | 原生 `python -m app.server`（`./data`）+ HTTP/inotify | 返检 85.5→FAIL/v2；复核 read=38/cutoff=38/名单 13；复制样例到 `data/inbox` → seq39 按 v2 判 FAIL（source=inotify） |
| Compose 编排校验 | `docker-compose v2.29.7 config` | 默认仅 `torque-recheck`；`--profile repro` 渲染 `incident-repro`；`--profile publish-check` 渲染新增 `publish-check`（SYS_PTRACE/seccomp=unconfined，运行 `verify_publish_atomicity.sh`）；主服务透传 `TORQUE_RECIPE_WRITE_FAULT`；YAML 与构建上下文 OK |
| 静态检查 | `compileall` / `bash -n` | 全部通过；`/static/app.css` 与三个页面正常渲染（测试客户端断言 200 与关键标记） |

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

## 10. 测试

```bash
python3 -m unittest discover -s tests -v      # 有 .venv 时用 .venv/bin/python
```

- `test_publish_atomicity.py`（本轮新增，10 个）：闸门钩子制造确定性慢写窗口，
  断言窗口内 `current()`/`versions()`/磁盘文件均为旧版、网页 `ingest` 与真实
  inotify 收件都按 v2.0 判定；写失败后内存/磁盘不变、临时文件清理、同版号
  重试成功且新件按新版判定；`fail-once` 自动恢复；两线程并发不同版号全部成功
  且新 `RecipeStore` 重载两版俱在；HTTP 层 500 JSON 契约、失败后旧版验件、
  同版号重试 200、慢写期间返检不被阻塞、两个独立 test client 并发 HTTP 发布
  不同版号后重启重载两版俱在；故障规格解析与环境变量装载；
- `test_recipes.py`：时间线选版、发布持久化/即时生效（成功提交后）、重复版本与非法限值、未来生效；
- `test_review.py`：13 条名单精确匹配、计数、启动后追加记录被截断、暂停冻结且入库照常；
- `test_api.py`：三个页面、返检、发布即生效、复核 API 全流程；
- `test_inotify.py`：ctypes 原生 watcher 收到真实 `IN_CLOSE_WRITE`。

## 11. 未完成项 / 限制（如实说明）

1. **本沙箱仍无 Docker 守护进程**（无 `docker`/`dockerd`/socket，无 root，
   无 sudo），因此**没有在本机真正执行 `docker compose up --build` 或
   `docker compose --profile publish-check run`**。本轮已下载 Compose v2.29.7
   独立二进制完成 `config` 校验（默认与两个 profile 均 rc=0），并用同一
   Python 3.11.2 原生运行同一套代码完成全部单元测试、29 项 e2e 与 40 项
   发布原子性核对（含真实 strace 跟踪）；Dockerfile 步骤（apt 装 strace/curl、
   pip 装锁定依赖、COPY 新脚本）未经真实 `docker build` 验证。在具备 Docker
   的环境执行 `docker compose --profile publish-check run --rm publish-check`
   即可复现第 8 节证据（构建需能访问 PyPI 与 Debian 源）。
2. 本机 Python 系统环境没有 Flask 且无 pip/venv（Debian 外部管理），本轮把
   `requirements.txt` 依赖装到 `/tmp/torque-pydeps` 并以 `PYTHONPATH` 运行，
   未改动仓库依赖与 `requirements.txt`；strace 是免 root 从 Debian bookworm
   包解包的 6.1（另解包 `libunwind8_1.6.2-3` 并经 `LD_LIBRARY_PATH` 加载），
   启动器放在 `/tmp/torque-tools/strace-wrap.sh`（仓库外）；
   `verify_publish_atomicity.sh` 依次支持 `STRACE_BIN`、PATH 中的 strace、
   `$REPO_ROOT/.tools/strace-deb`、`/home/node/tools/strace-deb`，
   容器镜像内则由 Dockerfile apt 安装标准 strace，无需上述 workaround。
3. 故障注入（慢写/写失败）是**显式测试钩子**：只在 `TORQUE_RECIPE_WRITE_FAULT`
   或代码赋值 `store.write_fault` 时生效，HTTP 没有暴露故障控制端点，默认生产
   运行路径零额外行为；注入的“写失败”在钩子点抛 `EIO`（strace 可见临时文件
   创建后立即清理 unlink），不是真实磁盘 ENOSPC/EIO 硬件故障，但提交协议对
   任意 `OSError` 的处理路径与真实写失败完全相同。
4. 第 7 节溢出复现用“消费端停止 read 的闸门 + 8500 个本地生成样例文件”
   确定性制造队列饱和窗口；这是对**真实内核 inotify 队列溢出**的真实 syscall
   复现（strace 与内核 `IN_Q_OVERFLOW` 均为实证），但洪峰流量是合成的，
   非真实产线报文；未修改 `fs.inotify.max_queued_events`（非 root，默认 16384
   已足够溢出）。
5. 未做真实浏览器自动化：配方页新交互通过模板渲染断言（含 `publish-error`
   容器与新文案）、HTTP 契约核对与既有 JS 辅助函数覆盖；失败提示走
   `textContent` 渲染，无 XSS 面。
6. 面向演示与值班场景，使用 Flask 内置 threaded server，**未加认证/鉴权/审计登录**，
   也未用 gunicorn；发布锁是**单进程内**线程锁（与本系统“一个容器一个 Python
   进程”的部署模型一致）；若将来多进程/多副本共享同一 `recipes.json`，还需
   `fcntl.flock` 与跨进程读-改-写协议。生产部署应加 WSGI 服务器、反向代理、
   权限与 HTTPS。
7. 未对接真实扭矩枪/PLC；测量输入为 JSON 文件、表单与 HTTP API 三种等价入口。
8. `RecordLog.read_complete()` 当前全量读入日志（种子 37 条、演示规模无压力）；
   若历史记录达百万级，复核应改为按 seq 流式分批扫描（复核框架已按候选列表逐条理，
   替换快照来源即可）。
9. 按约定**未创建 git commit**；本轮新增/修改均在工作区。初始快照的 git 索引
   呈“已暂存删除 + 工作区文件未跟踪”状态（环境归档所致），改动核对使用
   `git diff HEAD -- <path>` 与全量测试/脚本执行，未擅自重建索引或提交。
   `.venv/`、`evidence/runs/`、`data/review_state.json`、`__pycache__` 已由
   `.gitignore` 排除（本轮证据按既有惯例在 `evidence/` 根目录放整理件，原始
   运行产物在 `evidence/runs/`）。
10. 种子配方日期锚定叙事时间线（v2 于 2026-12-01 生效，主机时钟为 2026-12-09）；
    若在时钟早于 2026-12-01 的机器上直接用提交的 `data/`，“当前版本”会是 v1.0；
    正式使用时通过配方页发布真实版本即可。

## 12. 交付核对

交付前已核对（本轮）：

- `app/` 与 `scripts/` 全部 `compileall` 通过；三个 shell 脚本 `bash -n` 通过；
- 全套 **27 个 unittest 通过**（含新增 10 个提交协议用例），输出存
  `evidence/publish-fix-unittest-output.txt`；
- `scripts/verify_publish_atomicity.sh` 真实运行 **RESULT=PASS**：驱动 21/21、
  HTTP 19/19，strace 日志、`/proc` FD 快照、`records.jsonl` 版号记录与 summary
  完成时刻四方一致；整理证据见 `evidence/publish-atomicity-*`；
- 原 `scripts/demo_e2e.sh` 修复后重跑 **29/29 PASS**，13 条复核名单等既有语义不变；
- `docker-compose.yml` 通过 Compose v2.29.7 `config`（默认 + 两个 profile）；
- 未改动 `requirements.txt`、种子数据内容与既有页面结构；新增脚本均为纯标准库
  （驱动/HTTP 核对）或 bash 包装，沿用原 Dockerfile/Compose/网页与三种测量入口；
- 对仓库自带 `data/` 的最终处理：已用 `app.seed --data-dir data --force` 重置为
  纯净种子（`data/recipes.json` 仅 v1.0/v2.0、`data/records.jsonl` 37 条、
  `inbox/` 仅剩 `.gitkeep`、无 `review_state.json`）；所有故障演练均在
  `/tmp` 临时数据目录与 `evidence/runs/` 下完成，未污染提交数据。
