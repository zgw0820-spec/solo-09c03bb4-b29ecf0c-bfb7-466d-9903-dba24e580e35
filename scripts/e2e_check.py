#!/usr/bin/env python3
"""对一个已经启动的 uvicorn 服务做黑盒端到端核对。

用法: python3 scripts/e2e_check.py [BASE_URL]
默认 http://127.0.0.1:8000

覆盖：健康检查 -> 同时启动两路 -> A 路中途断流 -> A 超时失败且
不交付 -> B 路收齐并可下载 -> 全局额度归零 -> A 序号错误注入 ->
A 立即 seq_mismatch -> CAN 流水含 FF/FC/CF。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")

FAILURES: list[str] = []
CHECKS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILURES.append(name)


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

    def request(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        try:
            return status, json.loads(raw.decode("utf-8")) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return status, {"_raw": raw.decode("utf-8", errors="replace")}

    def get(self, path: str):
        return self.request("GET", path)

    def post(self, path: str, body=None):
        return self.request("POST", path, body if body is not None else {})

    def get_bytes(self, path: str):
        req = urllib.request.Request(self.base + path, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)


def channel(overview: dict, cid: str) -> dict:
    return next(c for c in overview["channels"] if c["cid"] == cid)


def wait_for(predicate, timeout: float, label: str):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(0.1)
    raise AssertionError(f"等待超时: {label}; 最后快照={json.dumps(last, ensure_ascii=False)[:800]}")


def main() -> int:
    c = Client(BASE)

    health = None
    for _ in range(60):
        try:
            status, health = c.get("/api/health")
            if status == 200 and health.get("ok"):
                break
        except OSError:
            pass
        time.sleep(0.2)
    else:
        print(f"无法连接服务 {BASE}")
        return 2
    check("GET /api/health", health.get("ok") is True and health.get("quota_total") == 256, str(health))

    c.post("/api/reset-all")
    status, body = c.post("/api/start-all")
    check(
        "POST /api/start-all 同时启动 A/B",
        status == 200 and set(body.get("started", [])) == {"A", "B"},
        f"status={status} started={body.get('started')}",
    )

    # ---- 断流场景：等 A 到达半途（已发 FC、收到若干字节）后注入 stall
    def a_ready():
        status, ov = c.get("/api/overview")
        if status != 200:
            return None
        a = channel(ov, "A")
        if a["state"] == "running" and a["fc_count"] >= 1 and a["received"] >= 40:
            return ov
        return None

    ov = wait_for(a_ready, 15, "A 到达断流注入点")
    a = channel(ov, "A")
    check("A 断流前已有进度与流控放行", a["received"] >= 40 and a["fc_count"] >= 1,
          f"received={a['received']} fc={a['fc_count']}")

    status, _ = c.post("/api/channels/A/fault/stall")
    check("POST A/fault/stall 接受注入", status == 200, f"status={status}")

    def a_failed():
        status, ov = c.get("/api/overview")
        if status == 200 and channel(ov, "A")["state"] == "failed":
            return ov
        return None

    ov = wait_for(a_failed, 15, "A 超时失败")
    a = channel(ov, "A")
    check("A 判定为 timeout 且仅终止本路", bool(a.get("error")) and a["error"]["kind"] == "timeout",
          str(a.get("error")))
    check("A 失败后额度归还（本路占用 0）", a["quota"]["used"] == 0, str(a["quota"]))
    check("A 未生成下载地址", a.get("download_url") is None)

    def b_done():
        status, ov = c.get("/api/overview")
        if status == 200 and channel(ov, "B")["state"] in ("complete", "failed"):
            return ov
        return None

    ov = wait_for(b_done, 40, "B 收齐")
    b = channel(ov, "B")
    check("B 在 A 断流期间继续并完成", b["state"] == "complete", str(b.get("error")))
    check("B 流控放行次数 >= 3（多窗口）", b["fc_count"] >= 3, f"fc_count={b['fc_count']}")
    check("B 单份记录超过 256B", (b["total_len"] or 0) > 256, f"total={b['total_len']}")
    check("全局共享额度最终归零", ov["quota"]["used"] == 0, json.dumps(ov["quota"], ensure_ascii=False))

    status, _raw, _hdr = c.get_bytes("/api/channels/A/download")
    check("A 残件下载被拒 (409)", status == 409, f"status={status}")

    status, blob, headers = c.get_bytes("/api/channels/B/download")
    check("B 完整记录可下载 (200)", status == 200 and len(blob) > 256,
          f"status={status} bytes={len(blob)}")
    check("B 下载内容是运行记录文本", "台架诊断盒".encode("utf-8") in blob and b"ECU-B" in blob,
          f"content-type={headers.get('content-type')}")

    # ---- 序号错误场景：复位 A 后单独启动，注入 seq
    status, _ = c.post("/api/channels/A/reset")
    check("A 复位 200", status == 200, f"status={status}")
    status, _ = c.post("/api/channels/A/start")
    check("A 重新启动 200", status == 200, f"status={status}")

    def a_fc():
        status, ov = c.get("/api/overview")
        if status == 200 and channel(ov, "A")["fc_count"] >= 1:
            return ov
        return None

    wait_for(a_fc, 10, "A 首次 FC")
    status, _ = c.post("/api/channels/A/fault/seq")
    check("POST A/fault/seq 接受注入", status == 200, f"status={status}")

    def a_seq_failed():
        status, ov = c.get("/api/overview")
        if status == 200 and channel(ov, "A")["state"] == "failed":
            return ov
        return None

    ov = wait_for(a_seq_failed, 10, "A 序号不符中止")
    a = channel(ov, "A")
    check("A 因 seq_mismatch 终止", bool(a.get("error")) and a["error"]["kind"] == "seq_mismatch",
          str(a.get("error")))
    check("A 序号错误后额度归还", a["quota"]["used"] == 0, str(a["quota"]))
    status, _raw, _ = c.get_bytes("/api/channels/A/download")
    check("A 序号错误残件不可下载 (409)", status == 409, f"status={status}")

    # ---- CAN 流水协议完整性
    status, frames_resp = c.get("/api/bus/frames?limit=500")
    frames = frames_resp.get("frames", []) if isinstance(frames_resp, dict) else []
    kinds = {f.get("pci", "").split()[0] for f in frames}
    check("CAN 流水包含 FF / CF / FC", {"FF", "CF", "FC"} <= kinds, f"kinds={sorted(kinds)} frames={len(frames)}")
    tx_ids = {f["id"] for f in frames if f.get("dir") == "TX"}
    rx_ids = {f["id"] for f in frames if f.get("dir") == "RX"}
    check("TX 走请求/FC ID 0x7E0/0x7E1", {"0x7E0", "0x7E1"} <= tx_ids, str(sorted(tx_ids)))
    check("RX 走响应 ID 0x7E8/0x7E9", {"0x7E8", "0x7E9"} <= rx_ids, str(sorted(rx_ids)))

    # ============================================================
    # 负载演练：占线时长 + 0x100 周期状态帧（仲裁/积压/迟发漏发/复位）
    # ============================================================
    c.post("/api/reset-all")
    status, d0 = c.get("/api/load-drill")
    check(
        "负载演练默认停止且占线 0ms（原取档方式）",
        status == 200 and d0.get("running") is False and d0.get("frame_bus_time_ms") == 0,
        str(d0),
    )

    # 先在不叠加取档流量时做“纯积压”演练：占线 30ms > 周期 20ms，必然积压
    status, d = c.post("/api/load-drill/config", {
        "frame_bus_time_ms": 30, "period_ms": 20, "policy": "drop_new",
    })
    check(
        "配置负载参数 30ms/20ms/drop_new",
        status == 200 and d["frame_bus_time_ms"] == 30 and d["policy"] == "drop_new",
        f"status={status}",
    )
    status, d = c.post("/api/load-drill/start", {})
    check("启动 0x100 状态帧", status == 200 and d["running"] is True, f"status={status}")
    time.sleep(0.8)
    status, d = c.get("/api/load-drill")
    st = d["stats"]
    check("纯积压下状态帧实际开传 > 0", st["sent"] > 0, str(st))
    check("占线 > 周期下出现迟发或漏发", st["late"] > 0 or st["missed"] > 0, str(st))
    status, d = c.post("/api/load-drill/stop", {})
    check("纯积压演练停止且无待发残留",
          status == 200 and d["running"] is False and d["pending"] == 0, str(d["stats"]))

    # 再用温和负载（占线 12ms < 周期 40ms，状态帧不会饿死高 ID 取档帧）
    # 叠加双路取档，验证 ISO-TP 超时按实际收发时刻起算仍可收齐
    status, d = c.post("/api/load-drill/config", {
        "frame_bus_time_ms": 12, "period_ms": 40, "policy": "drop_new",
    })
    check("切换温和负载 12ms/40ms", status == 200, f"status={status}")
    c.post("/api/load-drill/start", {})
    status, _ = c.post("/api/start-all")
    check("负载下同时启动两路取档", status == 200)

    def all_done():
        st, o = c.get("/api/overview")
        if st != 200:
            return None
        return o if all(ch["state"] in ("complete", "failed") for ch in o["channels"]) else None

    ov = wait_for(all_done, 60, "负载下两路收齐")
    for ch in ov["channels"]:
        check(
            f"通道 {ch['cid']} 占线负载下收齐（超时按实际收发时刻起算）",
            ch["state"] == "complete", str(ch.get("error")),
        )
    check("负载下共享额度最终归零", ov["quota"]["used"] == 0, str(ov["quota"]))

    # 再积累一点温和负载下的迟发/漏发样本
    time.sleep(0.6)
    status, d = c.get("/api/load-drill")
    st = d["stats"]
    check("温和负载下状态帧实际开传 > 0", st["sent"] > 0, str(st))
    check("周期记录含计划/开传时刻与状态", len(d["history"]) > 0 and all(
        "cycle" in h and "planned_at" in h and "status" in h for h in d["history"]
    ), str(d["history"][:2]))

    # 仲裁：流水里 0x100 是最小 CAN ID，且与取档帧共存
    status, fr = c.get("/api/bus/frames?limit=500")
    frames = fr.get("frames", [])
    arb_ids = sorted({f["arbitration_id"] for f in frames})
    check("0x100 与取档 ID 共存且为最小 CAN ID",
          arb_ids and arb_ids[0] == 0x100 and {0x7E0, 0x7E1, 0x7E8, 0x7E9} <= set(arb_ids),
          str([hex(x) for x in arb_ids]))
    st_frames = [f for f in frames if f["arbitration_id"] == 0x100]
    check("状态帧方向记为 ST 且 PCI 解码为 STATUS",
          all(f["dir"] == "ST" and f["pci"].startswith("STATUS") for f in st_frames),
          st_frames[0]["pci"] if st_frames else "none")
    check("流水带计划/开传时刻与占线时长",
          all(f["started_at"] and f["scheduled_at"] and "hold_ms" in f for f in st_frames),
          str(st_frames[0]) if st_frames else "none")

    # 停止状态帧：未开传帧撤回
    status, d = c.post("/api/load-drill/stop", {})
    check("停止状态帧且无待发残留",
          status == 200 and d["running"] is False and d["pending"] == 0, str(d["stats"]))

    # 切换 drop_old 策略后再验证计数口径（恢复占线 > 周期以制造积压）
    status, d = c.post("/api/load-drill/config", {
        "frame_bus_time_ms": 30, "period_ms": 20, "policy": "drop_old",
    })
    check("切换积压策略 drop_old 并恢复强负载",
          status == 200 and d["policy"] == "drop_old", f"status={status}")
    c.post("/api/load-drill/start", {})
    time.sleep(0.5)
    status, d = c.post("/api/load-drill/stop", {})
    st = d["stats"]
    check("drop_old 下漏发计数自洽（planned=sent+missed+pending+withdrawn）",
          st["planned"] == st["sent"] + st["missed"] + d["pending"] + st["withdrawn"], str(st))

    # 复位一路：本路未开传帧撤回、另一路重取不受影响（温和负载下进行）
    c.post("/api/load-drill/config", {"frame_bus_time_ms": 12, "period_ms": 40, "policy": "drop_new"})
    c.post("/api/load-drill/start", {})
    c.post("/api/channels/B/start")

    def b_receiving():
        st, o = c.get("/api/overview")
        if st != 200:
            return None
        bch = next(x for x in o["channels"] if x["cid"] == "B")
        return o if bch["received"] >= 20 else None

    wait_for(b_receiving, 20, "B 重取开始接收")
    status, snap = c.post("/api/channels/B/reset")
    check("复位 B 返回 idle 并撤回本路待发帧", status == 200 and snap["state"] == "idle", f"status={status}")
    # 重取不接收前轮残帧：重新启动后能完整收齐并下载（CRC 在服务端校验）
    c.post("/api/channels/B/start")

    def b_settled():
        st, o = c.get("/api/overview")
        if st != 200:
            return None
        bch = next(x for x in o["channels"] if x["cid"] == "B")
        return o if bch["state"] in ("complete", "failed") else None

    ov = wait_for(b_settled, 40, "B 重取收齐")
    b = next(x for x in ov["channels"] if x["cid"] == "B")
    check("B 重取完整收齐（未拼入前轮残帧）", b["state"] == "complete", str(b.get("error")))
    status, blob, _hdr = c.get_bytes("/api/channels/B/download")
    check("B 重取记录可下载", status == 200 and len(blob) > 256, f"status={status} bytes={len(blob)}")
    c.post("/api/load-drill/stop", {})

    # 运行中修改占线时长应被 409 拒绝
    c.post("/api/channels/A/start")
    status, _ = c.post("/api/load-drill/config", {"frame_bus_time_ms": 5})
    check("取档运行中修改占线时长被拒 (409)", status == 409, f"status={status}")
    c.post("/api/channels/A/reset")

    print(f"\n合计 {CHECKS} 项检查，失败 {len(FAILURES)} 项")
    if FAILURES:
        print("失败项: " + ", ".join(FAILURES))
        return 1
    print("E2E ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
