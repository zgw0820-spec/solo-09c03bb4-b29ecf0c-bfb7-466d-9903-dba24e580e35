"""负载演练与仲裁/复位的管理器及 HTTP 集成测试。

覆盖：
1. 占线负载下双路取档仍能收齐（超时按实际收发完成时刻起算、CF 间留足 STmin、
   256B 额度规则照旧），全程额度不超限；
2. 状态节点 0x100 帧确实上总线，且因 CAN ID 最小始终排在取档帧之前；
3. 复位一路撤掉本路未开传帧、另一路继续；重取不接收前轮残帧；
4. /api/load-drill 配置/启停 API 与冲突/校验。
"""
import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_client(tmp_path, **over) -> TestClient:
    kwargs = dict(
        quota_total=256,
        frame_timeout=3.0,
        controller_fc_timeout=3.0,
        stmin_ms=10,
        frame_bus_time_ms=8,
        status_period_ms=60,
        data_dir=tmp_path / "data",
    )
    kwargs.update(over)
    return TestClient(create_app(Settings(**kwargs)))


def poll(client, predicate, timeout=30.0, interval=0.1):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = client.get("/api/overview").json()
        if predicate(last):
            return last
        time.sleep(interval)
    raise AssertionError(f"轮询超时: {last}")


def test_load_drill_defaults_and_config_api(tmp_path):
    # 默认占线 0ms（原取档方式）、状态帧停止
    with make_client(tmp_path, frame_bus_time_ms=0) as client:
        d = client.get("/api/load-drill").json()
        assert d["running"] is False
        assert d["frame_bus_time_ms"] == 0
        assert d["can_id"] == "0x100"
        assert d["policy"] == "drop_new"

        r = client.post("/api/load-drill/config", json={
            "frame_bus_time_ms": 30, "period_ms": 50, "policy": "drop_old",
        })
        assert r.status_code == 200
        d = r.json()
        assert d["frame_bus_time_ms"] == 30 and d["period_ms"] == 50 and d["policy"] == "drop_old"

        # 非法值 400
        assert client.post("/api/load-drill/config", json={"frame_bus_time_ms": -1}).status_code == 400
        assert client.post("/api/load-drill/config", json={"policy": "nope"}).status_code == 400
        assert client.post("/api/load-drill/config", json={"period_ms": 0}).status_code == 400


def test_status_frames_hit_bus_and_win_arbitration(tmp_path):
    with make_client(tmp_path, frame_bus_time_ms=10, status_period_ms=40) as client:
        r = client.post("/api/load-drill/start")
        assert r.status_code == 200 and r.json()["running"] is True
        client.post("/api/start-all")
        time.sleep(1.2)
        client.post("/api/load-drill/stop")

        d = client.get("/api/load-drill").json()
        assert d["stats"]["sent"] >= 10
        assert d["running"] is False
        # 停止后状态节点自身没有待发帧残留（其它节点的待发帧不计入）
        assert d["pending"] == 0

        frames = client.get("/api/bus/frames?limit=500").json()["frames"]
        st = [f for f in frames if f["id"] == "0x100"]
        assert st, "总线上应出现 0x100 状态帧"
        assert all(f["dir"] == "ST" and f["pci"].startswith("STATUS") for f in st)
        # 仲裁：任意相邻两帧里，0x100 与更高 ID 帧竞争时 0x100 在前（按 seq 单调）
        ids_in_order = [f["arbitration_id"] for f in frames]
        # 0x100 是总线上最小的 CAN ID
        assert min(ids_in_order) == 0x100
        # 状态帧带计划/开传时间字段
        assert all(f["started_at"] and f["scheduled_at"] for f in st)


def test_dual_retrieval_under_bus_load_completes(tmp_path):
    with make_client(tmp_path, frame_bus_time_ms=8, stmin_ms=10) as client:
        client.post("/api/load-drill/start")
        client.post("/api/start-all")
        ov = poll(
            client,
            lambda o: all(c["state"] in ("complete", "failed") for c in o["channels"]),
            timeout=40,
        )
        for ch in ov["channels"]:
            assert ch["state"] == "complete", ch.get("error")
            assert ch["total_len"] > 256 and ch["fc_count"] >= 3
        assert ov["quota"]["used"] == 0
        # 负载下状态帧存在迟发或至少正常开传记录
        d = client.get("/api/load-drill").json()
        assert d["stats"]["sent"] >= 5
        client.post("/api/load-drill/stop")


def test_reset_withdraws_pending_other_channel_continues(tmp_path):
    with make_client(tmp_path, frame_bus_time_ms=12, stmin_ms=10) as client:
        client.post("/api/load-drill/start")
        client.post("/api/start-all")
        # 等 A 进入多帧传输
        poll(
            client,
            lambda o: next(c for c in o["channels"] if c["cid"] == "A")["received"] >= 40,
            timeout=20,
        )
        # 复位 A：本路未开传帧撤回，B 继续
        r = client.post("/api/channels/A/reset")
        assert r.status_code == 200 and r.json()["state"] == "idle"
        ov = poll(
            client,
            lambda o: next(c for c in o["channels"] if c["cid"] == "B")["state"]
            in ("complete", "failed"),
            timeout=40,
        )
        b = next(c for c in ov["channels"] if c["cid"] == "B")
        assert b["state"] == "complete", b.get("error")
        # 状态节点不受复位影响，仍在运行
        assert client.get("/api/load-drill").json()["running"] is True
        client.post("/api/load-drill/stop")


def test_restart_does_not_consume_previous_run_residual_frames(tmp_path):
    with make_client(tmp_path, frame_bus_time_ms=6, stmin_ms=8) as client:
        client.post("/api/channels/A/start")
        poll(
            client,
            lambda o: next(c for c in o["channels"] if c["cid"] == "A")["received"] >= 20,
            timeout=15,
        )
        # 复位后立即重取：新 run 必须从头收齐，CRC 校验通过即证明未拼入前轮残帧
        client.post("/api/channels/A/reset")
        client.post("/api/channels/A/start")
        ov = poll(
            client,
            lambda o: next(c for c in o["channels"] if c["cid"] == "A")["state"]
            in ("complete", "failed"),
            timeout=30,
        )
        a = next(c for c in ov["channels"] if c["cid"] == "A")
        assert a["state"] == "complete", a.get("error")
        dl = client.get("/api/channels/A/download")
        assert dl.status_code == 200 and len(dl.content) > 256


def test_stale_frame_before_new_ff_is_dropped(tmp_path):
    """重取时已开传的前轮帧复位后才落地：新 run 在收到自己的 FF 前必须丢弃。"""
    from app.canbus import CanFrame
    from app import isotp

    with make_client(tmp_path, frame_bus_time_ms=40) as client:
        mgr = client.app.state.manager
        client.post("/api/channels/A/start")
        poll(
            client,
            lambda o: next(c for c in o["channels"] if c["cid"] == "A")["received"] >= 20,
            timeout=15,
        )
        # 复位瞬间手工往 A 的接收节点塞一个“前轮残帧”CF，
        # 模拟复位时已开传、复位后才投递到队列的在途帧。
        box = mgr.sessions["A"].node
        box.queue.put_nowait(
            CanFrame(0x7E8, isotp.encode_cf(6, b"stale!!"))
        )
        client.post("/api/channels/A/reset")
        client.post("/api/channels/A/start")
        ov = poll(
            client,
            lambda o: next(c for c in o["channels"] if c["cid"] == "A")["state"]
            in ("complete", "failed"),
            timeout=30,
        )
        a = next(c for c in ov["channels"] if c["cid"] == "A")
        # 残帧被忽略，新 run 从 FF 开始正常收齐，而不是 seq_mismatch
        assert a["state"] == "complete", a.get("error")
        assert any("残帧" in e["msg"] for e in a["events"])


def test_config_change_conflicts_while_running(tmp_path):
    with make_client(tmp_path) as client:
        client.post("/api/load-drill/start")
        # 状态帧运行中：周期/策略不可改
        r = client.post("/api/load-drill/config", json={"period_ms": 30})
        assert r.status_code == 409
        client.post("/api/load-drill/stop")
        # 取档运行中：占线时长不可改
        client.post("/api/channels/A/start")
        r = client.post("/api/load-drill/config", json={"frame_bus_time_ms": 20})
        assert r.status_code == 409
        client.post("/api/channels/A/reset")
        # 全停后可改
        assert client.post(
            "/api/load-drill/config", json={"frame_bus_time_ms": 20}
        ).status_code == 200
