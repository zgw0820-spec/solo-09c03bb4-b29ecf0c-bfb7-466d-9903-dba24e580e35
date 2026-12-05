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

    def post(self, path: str):
        return self.request("POST", path, {})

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

    print(f"\n合计 {CHECKS} 项检查，失败 {len(FAILURES)} 项")
    if FAILURES:
        print("失败项: " + ", ".join(FAILURES))
        return 1
    print("E2E ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
