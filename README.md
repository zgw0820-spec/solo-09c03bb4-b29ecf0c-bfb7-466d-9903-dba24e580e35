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
  `BENCH_STMIN_MS`（CF 帧间节奏，默认 15ms）、`BENCH_QUOTA_TOTAL`（默认 256）。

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
| GET | `/api/channels/{cid}/download` | 收齐后下载该路记录（否则 409） |
| GET | `/api/records` | 已完成记录列表 |
| GET | `/api/records/{name}/download` | 按文件名下载（路径穿越已防护） |

## 目录结构

```
app/
  main.py        FastAPI 路由、生命周期、静态页挂载
  config.py      环境变量配置与通道定义
  canbus.py      进程内虚拟经典 CAN 总线 / 节点 / 流水
  isotp.py       SF/FF/CF/FC 编解码、PCI 描述、窗口规划
  records.py     确定性运行记录正文 + 信封(魔数/长度/CRC32)
  quota.py       256B 共享额度账本（pending/granted）
  spool.py       写后缓冲 + 阈值/块边界刷盘
  controllers.py 两台模拟控制器（脚本发送 + 故障注入）
  session.py     诊断盒侧单路 ISO-TP 接收状态机
  manager.py     总线/控制器/会话/账本的装配与 API 快照
  web/           index.html + styles.css + app.js（原生 JS，无构建）
tests/           28 项 pytest（协议/账本/全链路/HTTP）
scripts/         selftest.sh、e2e_check.py（真实服务黑盒核对）
Dockerfile       python:3.12-slim + uvicorn + healthcheck
docker-compose.yml
```

## 自测结果（本次开发实测）

- `python -m pytest tests/ -q`：**28 passed**
  （ISO-TP 编解码/序号回绕/窗口规划 18 项、额度账本 6 项、
  管理器全链路 4 项、HTTP 6 项；全链路用例包含双路完成且额度峰值 ≤256、
  断流隔离、序号错误、运行中重复启动冲突与复位重跑）。
- `bash scripts/selftest.sh`：pytest 全过 + 真实 uvicorn（127.0.0.1:8123）
  + `scripts/e2e_check.py`：**23/23 PASS**。
- 另以默认配置（STmin=15ms、frame_timeout=4s、`data/`）启动 uvicorn
  于 :8000 复跑同一黑盒脚本：**23/23 PASS**；服务日志无异常堆栈。
- 实测关键数据（默认配置一轮）：A/B 记录信封 596/857 B（均 >256）；
  B 共 7 次 FC 放行；A 注入断流后约 4s 判 `timeout`，A 额度归零、
  下载 409、spool 无残留；B 同期完成并下载 844 B 正文（CRC 元数据
  `949E0C18` 等）；序号注入在 SN 期望 2 实发 3（另一轮落在期望 E 实发 F）
  时均立即 `seq_mismatch`；CAN 流水含 FF/CF/FC/SF，
  TX 仅 `0x7E0/0x7E1`、RX 仅 `0x7E8/0x7E9`。
- `node --check app/web/app.js` 通过；前端 `#id` 与 HTML 契约核对通过；
  `docker-compose.yml` 经 YAML 解析与 22 项 Compose/Dockerfile 一致性
  静态校验（端口插值、额度环境变量、卷挂载、CMD/HEALTHCHECK、导入路径等）全部通过。
- 额外用 **jsdom 加载真实页面并执行 `app.js`**（注入 fetch 打到真实 uvicorn）
  做浏览器级冒烟：**25/25 通过**——两张卡片渲染、点击“同时启动两路”后
  A/B 徽标转完成、FC 次数与下载链接出现、CAN 表与记录列表渲染；
  复位后再次启动并点击 A 的“模拟半途断流”，页面正确显示超时错误框、
  A 无下载链接且额度归零，B 仍完成；全过程无未捕获 JS 错误。

## 已知限制 / 未完成项

1. 本沙箱内没有 Docker 守护进程（`/.dockerenv` 存在但 `CapEff=0`、
   无 sudo/用户命名空间），**未能实际执行 `docker compose build/up`**；
   Dockerfile 与 Compose 按标准 python:3.12-slim 编写，依赖版本即本机
   实测通过的版本，建议在有 Docker 的环境执行一次 `docker compose up --build`
   做最终确认。
2. 虚拟 CAN 是**帧级软件总线**（同进程 asyncio 队列），未接 Linux
   `vcan`/SocketCAN，因此不验证真实内核 CAN 驱动与波特率/总线错误；
   ISO-TP 语义（PCI、SN、FC、STmin、长度与填充）按经典 CAN 规范实现。
3. 网页未在 Chromium/Firefox 等真实浏览器中人工点击（环境无浏览器）；
   已用 jsdom 执行真实前端脚本并模拟点击完成 25 项 DOM 级核对，
   后端交互另由 HTTP 黑盒脚本与 pytest 覆盖。
4. 故障注入为台架模拟手段：`stall` 是取消控制器发送任务使总线静默，
   并非物理拔线；`seq` 为一次性故意错号。
