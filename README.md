# 台架诊断盒 · CAN 取档台

从**同一条本地虚拟经典 CAN 总线**上取回两台模拟控制器（ECU-A / ECU-B）的运行记录。
后端用 **FastAPI** 提供取档页与 JSON API；总线、控制器与 ISO-TP 协议栈均为
进程内实现，无需真实 CAN 硬件、`vcan` 或特权容器。

- 经典 CAN（11-bit ID、8 字节数据场）上的 **ISO 15765-2 (ISO-TP)**：
  单帧请求、首帧 FF、连续帧 CF（SN 0–15 循环、跨窗口连续）、
  诊断盒主动发送 **流控帧 FC(CTS, BS, STmin)**。
- 网页可**同时启动两路取档**，实时查看各路进度、**流控放行次数（FC 数）**、
  两类额度占用、事件日志与 CAN 报文流水。
- 可对任一路注入**半途断流**（控制器静默 → 接收超时）或**帧序号错误**。
- **负载演练（新增）**：网页可设置**每帧固定占线时长**与独立模拟节点的
  **0x100 周期状态帧**（默认占线 0ms、状态帧停止，完全沿用原取档方式）；
  状态帧可随时启停，停止撤掉尚未开传的待发帧；总线空闲时**待发帧中
  CAN ID 最小的先发、整帧发完才投递**；状态节点最多留 1 帧待发，积压时
  可选**舍新帧/舍旧帧**，页面列出各周期的计划时刻、开传时刻、迟发与漏发。
- 两路**共享 256 字节接收额度**：`已收到但未落盘` 与
  `已准许发送但尚未收到` 两类负载都计入；单份记录（约 0.6–0.9 KB）
  可超过限额，靠多轮 FC 窗口滑动接收；单路公平切片 128 B，
  一路等帧/断流占满预留时，另一路仍能继续。
- **收齐 + CRC32 校验通过才提供下载**；超时或序号不符只终止本路、
  归还本路全部额度、删除 spool 残件，不交付残件，另一路不受影响。
- 用 **Docker Compose** 一条命令启动网页。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 宿主机端口可用 `BENCH_WEB_PORT=9000 docker compose up --build` 覆盖。
- 取回的记录与元数据保存在命名卷 `bench-data`（容器内 `/app/data/records`），
  容器重建后仍可通过 `/api/records` 下载。
- 可调环境变量（见 `docker-compose.yml`）：
  `BENCH_FRAME_TIMEOUT`（断流后判定超时秒数，默认 4.0）、
  `BENCH_STMIN_MS`（CF 帧间节奏，默认 15ms）、`BENCH_QUOTA_TOTAL`（默认 256）、
  `BENCH_FRAME_BUS_TIME_MS`（每帧固定占线毫秒，默认 0=即时投递/原取档方式）、
  `BENCH_STATUS_PERIOD_MS`（0x100 状态帧周期毫秒，默认 100）、
  `BENCH_STATUS_BACKLOG_POLICY`（积压策略 `drop_new` 默认 / `drop_old`）。
  上述占线/周期/策略也可在网页“负载演练”面板运行时调整（占线时长需在
  取档与状态帧均停止时修改，周期/策略需在状态帧停止时修改）。

> 本仓库在一个没有 Docker 守护进程、也无 `CAP_SYS_ADMIN` 的构建沙箱中完成开发与自测，
> 因此 `docker compose build/up` 未在该沙箱内实际执行；应用已用真实 uvicorn 进程
> 完成全部黑盒自测（见下文“自测结果”），Compose 文件通过 YAML 与
> `docker compose config` 校验。

## 本地直接运行（无需 Docker）

要求 Python 3.11+：

```bash
pip install -r requirements.txt        # fastapi + uvicorn
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 打开 http://127.0.0.1:8000
```

一键自测（pytest 28 项 + 拉起 uvicorn + 23 项黑盒 E2E）：

```bash
bash scripts/selftest.sh               # 默认端口 8123，可用参数指定
# 或先启动服务后单独跑黑盒：
python scripts/e2e_check.py http://127.0.0.1:8000
```

仅跑测试：

```bash
python -m pytest tests/ -q
```

## 总线与地址约定

| 通道 | 控制器 | 请求/FC ID（诊断盒→控制器） | 响应 ID（控制器→诊断盒） | 记录信封总长 |
| --- | --- | --- | --- | --- |
| A | ECU-A | `0x7E0` | `0x7E8` | 约 596 B（正文 ≥520 B） |
| B | ECU-B | `0x7E1` | `0x7E9` | 约 857 B（正文 ≥820 B） |

ID 采用 UDS 风格的 `请求=0x7E0+n / 响应=0x7E8+n` 配对。
FC 由接收方（诊断盒）发在控制器监听的请求 ID 上，与真实 ISO-TP 方向一致。

## 一次取档的数据流

```
网页 POST /api/start-all
  └─ 两个 RetrievalManager 会话并发运行（各自 asyncio 任务 + 独立过滤队列）
     诊断盒 --SF(cmd=0x01)--> ECU
     ECU   --FF(total, 6B)----> 诊断盒        # 6B 计入 pending（已收未落盘）
     诊断盒 --FC(CTS,BS,STmin)--> ECU         # 按额度规划窗口，预留 grant 字节
                                              # fc_count += 1（网页“流控放行次数”）
     ECU   --CF SN=1..BS (每帧7B, STmin节拍)> 诊断盒
                                              # grant 等额转为 pending；写写后缓冲
     窗口收满 -> spool 刷盘 -> pending 释放 -> 再发 FC（循环）
     收齐 -> CRC32/魔数/长度/通道校验 -> 写 data/records/ECU-*.log + .json 元数据
     -> 状态 complete，开放下载；额度归零
```

故障路径：

- **断流（stall）**：控制器任务被取消、总线静默；诊断盒在 `frame_timeout`
  内等不到下一帧 → `failed/timeout`，删除 `spool/<cid>-*.part`，
  `ledger.release_session(cid)` 归还该路 `pending+granted` 全部额度。
- **序号错误（seq）**：控制器把下一个 CF 的 SN 故意 +1；诊断盒比对期望 SN
  不符 → 立即 `failed/seq_mismatch`，同样只清理本路。

## 负载演练：仲裁调度与 0x100 周期状态帧

### 总线仲裁与固定占线（`app/canbus.py`）

原总线“发送即投递”。现改为带仲裁的调度模型，**占线时长为 0 时行为与原版
完全一致（即时投递）**，因此默认取档方式不变：

1. 节点 `send()` 只把帧放入总线待发队列，返回可撤回的 `BusToken`；
2. 后台单任务调度器在总线**空闲**时，从所有待发帧里选 **CAN ID 最小**
   的一帧（同 ID 按入队先后），占住总线 `frame_bus_time` 毫秒模拟整帧发送，
   **整帧发完才投递**到接收节点并记录流水（含计划/开传/投递时刻）；
3. 待发帧在**开传之前**可撤回（按节点批量撤回或按 token 撤回）；
   已经开传的帧不在待发队列，**不可撤回、照常发完**。

### 0x100 状态节点（`app/status_node.py`）

独立的只发不收节点，按固定周期在 CAN ID `0x100`（低于取档链路的
`0x7E0/0x7E1/0x7E8/0x7E9`，仲裁恒胜）发 8 字节状态帧（首字节 `0x10` 标记 +
周期号 u32BE + 运行标记）。

- **最多保留 1 帧待发**：周期到点时上一帧仍未开传即判积压，策略二选一
  （页面注明当前策略）：
  - `drop_new` 舍新帧（默认）：本周期帧记**漏发**，旧待发帧保留；
  - `drop_old` 舍旧帧：撤回旧待发帧并记**漏发**，新周期帧顶替入队。
- **迟发**：帧实际开传时刻已到下一个周期计划时刻（`开传 ≥ 计划+周期`）。
- 页面周期表逐周期列出**计划时刻、开传时刻、延迟、状态
  （准时/迟发/漏发/待发/已撤回）与说明**，并汇总计划数、实发数、
  **迟发次数、漏发次数**、停止撤回数。
- **随时启停**：停止时撤掉该节点所有未开传待发帧（已开传的照常发完），
  重新启动从周期 0 重新计时并清零统计。

### 与取档语义的衔接

- ISO-TP 对端的等待（诊断盒 `frame_timeout`、控制器等 FC）都基于
  **帧实际投递到接收队列的时刻**起算；CF 之间仍严格保留 FC 通告的
  **STmin**；256 字节共享接收额度规则完全不变。
- **复位一路**：撤回本路诊断盒/控制器**尚未开传**的待发帧，已开传的照常
  发完，并清空两端接收队列；**重取不接收前轮残帧**——新 run 在收到自己的
  FF 之前到达的帧一律丢弃（总线全局 FIFO 保证新 SF/FF 之前的在途旧帧都先
  落地），因此不会把前轮 CF 拼进新一轮重组；另一路与状态节点继续运行。

## 额度模型（256 B 共享）

账本 `app/quota.py` 对每路维护两个桶：

- `pending`：已到达 ISO-TP 层、进入写盘缓冲但尚未刷入 spool 的字节；
- `granted`：已发出 FC 并按窗口 BS 预留、对应 CF 尚未到达的有效字节。

恒等式：`Σ(pending + granted) ≤ 256`。CF 到达时 `granted → pending`
（总额不变）；刷盘时 `pending` 下降；会话结束（成功/失败/复位）该路清零。
窗口规划 `app/isotp.py::plan_fc_window` 同时受全局空闲额度与
单路 128 B 公平切片约束，保证两路并发与“一路等待另一路继续”的活性。
网页顶部额度条与每张卡片的三个指标都来自同一账本快照。

## HTTP API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 取档页（`app/web/index.html`） |
| GET | `/api/health` | 健康检查（Compose healthcheck 使用） |
| GET | `/api/config` | 额度/超时/通道与 CAN ID 配置 |
| GET | `/api/overview` | 全局额度 + 两路完整快照（进度/FC 数/额度/事件/错误） |
| GET | `/api/bus/frames?after=<seq>&limit=` | 虚拟总线流水（含 HEX 与 PCI 解码、TX/RX） |
| POST | `/api/start-all` | 同时启动 A/B（已在运行的路跳过） |
| POST | `/api/channels/{A\|B}/start` | 启动/重新启动单路（运行中返回 409） |
| POST | `/api/channels/{cid}/reset` | 终止并复位本路、归还额度 |
| POST | `/api/reset-all` | 两路复位 |
| POST | `/api/channels/{cid}/fault/stall` | 注入半途断流 |
| POST | `/api/channels/{cid}/fault/seq` | 注入下一 CF 序号错误 |
| GET | `/api/load-drill` | 负载演练快照（占线时长/周期/策略/启停/统计/近期周期） |
| POST | `/api/load-drill/config` | 设置占线时长、状态帧周期、积压策略（运行冲突返回 409，非法值 400） |
| POST | `/api/load-drill/start` | 启动 0x100 周期状态帧（统计清零、周期号归 0） |
| POST | `/api/load-drill/stop` | 停止状态帧并撤回未开传待发帧（已开传的发完） |
| GET | `/api/channels/{cid}/download` | 收齐后下载该路记录（否则 409） |
| GET | `/api/records` | 已完成记录列表 |
| GET | `/api/records/{name}/download` | 按文件名下载（路径穿越已防护） |

## 目录结构

```
app/
  main.py        FastAPI 路由、生命周期、静态页挂载
  config.py      环境变量配置与通道定义
  canbus.py      进程内虚拟经典 CAN 总线：仲裁调度/固定占线/待发撤回/流水
  status_node.py 负载演练 0x100 周期状态帧节点（1 帧待发槽、积压策略、迟发漏发）
  isotp.py       SF/FF/CF/FC 编解码、PCI 描述、窗口规划
  records.py     确定性运行记录正文 + 信封(魔数/长度/CRC32)
  quota.py       256B 共享额度账本（pending/granted）
  spool.py       写后缓冲 + 阈值/块边界刷盘
  controllers.py 两台模拟控制器（脚本发送 + 故障注入）
  session.py     诊断盒侧单路 ISO-TP 接收状态机（含重取残帧丢弃）
  manager.py     总线/控制器/会话/账本/状态节点的装配与 API 快照
  web/           index.html + styles.css + app.js（原生 JS，无构建）
tests/           46 项 pytest（协议/账本/全链路/HTTP/仲裁/状态节点/负载演练）
scripts/         selftest.sh、e2e_check.py（真实服务黑盒核对，46 项）
Dockerfile       python:3.12-slim + uvicorn + healthcheck
docker-compose.yml
```

## 自测结果（本次开发实测）

- `python -m pytest tests/ -q`：**46 passed**
  （原有用例 28 项全保留：ISO-TP 编解码/序号回绕/窗口规划、额度账本、
  管理器全链路、HTTP；新增 **18 项**：总线仲裁/固定占线/待发撤回 5 项、
  状态节点两种积压策略与迟发漏发统计 6 项、负载演练 HTTP/管理器集成 7 项，
  含重取残帧丢弃回归）。
- `bash scripts/selftest.sh`：pytest 全过 + 真实 uvicorn +
  `scripts/e2e_check.py`：**46/46 PASS**；uvicorn 日志无异常堆栈。
- 仲裁实测：总线同时存在 `0x100/0x7E0/0x7E1/0x7E8/0x7E9` 时，
  流水里 **0x100 恒为最小 CAN ID 并先于同批待发帧开传**；每帧按设定
  占线时长串行发完才投递（流水含 `scheduled_at/started_at/hold_ms`）。
- 积压实测（占线 30ms > 周期 20ms，drop_new，约 1s）：
  计划 51 帧、实发 34、**迟发 16、漏发 16**、停止撤回 1；
  切到 drop_old 同量级负载：计划 31、实发 24、迟发 2、漏发 6、停止撤回 1，
  且恒等式 `计划=实发+漏发+待发+撤回` 成立。
- 温和负载（占线 12ms、周期 40ms）叠加双路取档：A/B 记录信封
  596/857 B 均完整收齐（FC 5/7 次），全程共享额度峰值 ≤256、终态归零；
  状态帧计划 106、实发 106、**迟发 0、漏发 0**，证明占线不超过周期时
  周期帧可按期上总线。
- 复位/重取实测：取档中途复位 A，本路未开传帧撤回、接收队列清空，
  重取后 A 正常 `complete`（服务端 CRC 校验通过即证明未拼入前轮残帧），
  B 路与状态节点不受影响继续运行。
- `node --check app/web/app.js` 通过；`docker-compose.yml` 经 YAML 解析
  校验通过（新增 3 个 `BENCH_*` 环境变量均带默认值）。
- 用 **jsdom 加载真实页面并执行 `app.js`**（fetch 打到真实 uvicorn）
  做浏览器级冒烟：**20/20 通过**——演练面板渲染、参数应用、状态帧启停、
  周期表/迟发漏发计数刷新、负载下双路徽标转完成、总线表 ST 行与延迟列、
  全过程无未捕获 JS 错误。

## 已知限制 / 未完成项

1. 本沙箱内没有 Docker 守护进程（`docker`/`docker compose` 命令不存在），
   **未能实际执行 `docker compose build/up`**；Dockerfile 未改动、Compose
   仅新增带默认值的环境变量，应用已用真实 uvicorn 进程完成全部黑盒自测，
   建议在有 Docker 的环境执行一次 `docker compose up --build` 做最终确认。
2. 虚拟 CAN 是**帧级软件总线**（同进程 asyncio 队列 + 单任务仲裁调度），
   未接 Linux `vcan`/SocketCAN，不验证真实内核 CAN 驱动、波特率/位填充与
   总线错误；仲裁用“CAN ID 最小先发 + 固定占线时长”建模经典 CAN 非破坏性
   仲裁，ISO-TP 语义（PCI、SN、FC、STmin、长度与填充）按规范实现。
3. 当占线时长 ≥ 状态帧周期且总线上只有状态帧时，0x100 因 ID 最小会持续
   赢得仲裁，高 ID 取档帧可能长期排队（真实 CAN 低 ID 高优先级的预期行为）；
   观察“取档与周期帧共存”应使用占线 < 周期的温和参数（页面与 E2E 默认如此）。
4. 网页未在 Chromium/Firefox 等真实浏览器中人工点击（环境无浏览器）；
   已用 jsdom 执行真实前端脚本并模拟点击完成 20 项 DOM 级核对，
   后端交互另由 HTTP 黑盒脚本与 pytest 覆盖。
5. 故障注入为台架模拟手段：`stall` 是取消控制器发送任务使总线静默，
   并非物理拔线；`seq` 为一次性故意错号。
