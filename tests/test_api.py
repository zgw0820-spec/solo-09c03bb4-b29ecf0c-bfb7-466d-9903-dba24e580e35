"""FastAPI HTTP 层测试：页面/静态资源、API 状态码、双路流程、
HTTP 故障注入与下载权限。使用 Starlette TestClient（真实 ASGI +  lifespan）。
"""
import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.records import build_envelope


def make_client(tmp_path, **over) -> TestClient:
    kwargs = dict(
        quota_total=256,
        frame_timeout=1.0,
        controller_fc_timeout=0.6,
        stmin_ms=0,
        data_dir=tmp_path / "data",
    )
    kwargs.update(over)
    settings = Settings(**kwargs)
    app = create_app(settings)
    client = TestClient(app)
    return client


def poll_overview(client, predicate, timeout=20.0, interval=0.08):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get("/api/overview")
        assert resp.status_code == 200
        last = resp.json()
        if predicate(last):
            return last
        time.sleep(interval)
    raise AssertionError(f"轮询超时，最后快照: {last}")


def test_index_and_static_and_health(tmp_path):
    with make_client(tmp_path) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "台架诊断盒" in r.text
        assert "/static/app.js" in r.text

        js = client.get("/static/app.js")
        assert js.status_code == 200
        assert "start-all" in js.text

        css = client.get("/static/styles.css")
        assert css.status_code == 200
        assert "quota" in css.text

        h = client.get("/api/health").json()
        assert h["ok"] is True and h["quota_total"] == 256

        cfg = client.get("/api/config").json()
        assert {c["cid"] for c in cfg["channels"]} == {"A", "B"}
        assert cfg["channels"][0]["request_id"] == "0x7E0"


def test_download_blocked_before_complete(tmp_path):
    with make_client(tmp_path) as client:
        r = client.get("/api/channels/A/download")
        assert r.status_code == 409
        assert "尚未收齐" in r.json()["detail"]


def test_full_dual_retrieval_and_downloads(tmp_path):
    with make_client(tmp_path) as client:
        r = client.post("/api/start-all")
        assert r.status_code == 200
        body = r.json()
        assert set(body["started"]) == {"A", "B"}

        overview = poll_overview(
            client,
            lambda o: all(c["state"] == "complete" for c in o["channels"]),
            timeout=25.0,
        )
        for ch in overview["channels"]:
            assert ch["state"] == "complete"
            assert ch["total_len"] > 256
            assert ch["fc_count"] >= 3
            assert ch["quota"]["used"] == 0
            assert ch["download_url"]

        # 全局额度归零，且全程账本口径自洽
        assert overview["quota"]["used"] == 0
        assert overview["quota"]["total"] == 256

        # 两路下载内容与确定性记录正文逐字节一致
        for cid, target, seed in (("A", 520, 0xA101), ("B", 820, 0xB202)):
            dl = client.get(f"/api/channels/{cid}/download")
            assert dl.status_code == 200
            expected = build_envelope(cid, target, seed)[13:]
            assert dl.content == expected
            assert dl.headers["content-type"].startswith("text/plain")

        records = client.get("/api/records").json()["records"]
        assert len(records) == 2
        for rec in records:
            r2 = client.get(rec["download_url"])
            assert r2.status_code == 200 and len(r2.content) > 256

        # CAN 流水里能看到 FF/FC/CF
        frames = client.get("/api/bus/frames?limit=500").json()["frames"]
        pci_kinds = {f["pci"].split()[0] for f in frames}
        assert {"FF", "CF", "FC"} <= pci_kinds


def test_stall_fault_via_http_isolates_channel(tmp_path):
    with make_client(tmp_path, stmin_ms=4, frame_timeout=0.7) as client:
        assert client.post("/api/start-all").status_code == 200

        # 等到 A 已经开始收 CF
        overview = poll_overview(
            client,
            lambda o: (
                next(c for c in o["channels"] if c["cid"] == "A")["fc_count"] >= 1
                and next(c for c in o["channels"] if c["cid"] == "A")["received"] >= 40
            ),
            timeout=10.0,
        )
        a = next(c for c in overview["channels"] if c["cid"] == "A")
        assert a["state"] == "running"

        r = client.post("/api/channels/A/fault/stall")
        assert r.status_code == 200
        assert r.json()["state"] == "running"

        # A 超时失败
        failed = poll_overview(
            client,
            lambda o: next(c for c in o["channels"] if c["cid"] == "A")["state"] == "failed",
            timeout=8.0,
        )
        a = next(c for c in failed["channels"] if c["cid"] == "A")
        assert a["error"]["kind"] == "timeout"
        assert a["quota"]["used"] == 0

        # B 仍完成
        done = poll_overview(
            client,
            lambda o: next(c for c in o["channels"] if c["cid"] == "B")["state"]
            in ("complete", "failed"),
            timeout=20.0,
        )
        b = next(c for c in done["channels"] if c["cid"] == "B")
        assert b["state"] == "complete", b["error"]

        # A 无下载（409），B 可下载
        assert client.get("/api/channels/A/download").status_code == 409
        dl_b = client.get("/api/channels/B/download")
        assert dl_b.status_code == 200 and len(dl_b.content) > 256

        # 全局额度最终为 0
        assert done["quota"]["used"] == 0


def test_seq_fault_via_http(tmp_path):
    with make_client(tmp_path, stmin_ms=5, frame_timeout=1.0) as client:
        assert client.post("/api/channels/A/start").status_code == 200
        poll_overview(
            client,
            lambda o: next(c for c in o["channels"] if c["cid"] == "A")["fc_count"] >= 1,
            timeout=8.0,
        )
        r = client.post("/api/channels/A/fault/seq")
        assert r.status_code == 200
        snap = poll_overview(
            client,
            lambda o: next(c for c in o["channels"] if c["cid"] == "A")["state"] == "failed",
            timeout=8.0,
        )
        a = next(c for c in snap["channels"] if c["cid"] == "A")
        assert a["error"]["kind"] == "seq_mismatch"
        assert client.get("/api/channels/A/download").status_code == 409


def test_status_codes_and_validation(tmp_path):
    with make_client(tmp_path, stmin_ms=20) as client:
        # 未知通道
        assert client.post("/api/channels/Z/start").status_code == 404
        assert client.get("/api/channels/Z/download").status_code == 404
        assert client.post("/api/channels/Z/fault/stall").status_code == 404
        # 非法故障模式
        assert client.post("/api/channels/A/fault/boom").status_code == 400
        # 未运行时注入故障 -> 409
        assert client.post("/api/channels/A/fault/stall").status_code == 409

        # 启动 A 后重复启动 -> 409（STmin=20ms 保证仍在传输中）
        assert client.post("/api/channels/A/start").status_code == 200
        assert client.post("/api/channels/A/start").status_code == 409

        # 复位 -> idle
        r = client.post("/api/channels/A/reset")
        assert r.status_code == 200
        assert r.json()["state"] == "idle"
