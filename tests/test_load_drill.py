"""负载演练与总线仲裁/撤回的单元测试。

覆盖：
1. 虚拟总线仲裁：空闲时待发帧中 CAN ID 最小的先发，同 ID 按入队顺序；
2. 每帧固定占线时长：整帧发完才投递，占线期间新到帧排队等待；
3. 待发帧撤回：未开传可撤，已开传撤不掉、照常发完；
4. 0x100 状态节点：周期计划/开传/迟发/漏发统计，两种积压策略，
   停止时撤回未开传帧；
5. 占线为 0 时退化为即时投递（原取档方式）。
"""
import asyncio

import pytest

from app.canbus import CanFrame, VirtualCANBus
from app.status_node import (
    DROP_NEW,
    DROP_OLD,
    POLICY_LABELS,
    STATUS_CAN_ID,
    StatusNode,
    decode_status_frame,
    encode_status_frame,
)


def run(coro):
    return asyncio.run(coro)


async def collect(node, n, timeout=2.0):
    frames = []
    for _ in range(n):
        frames.append(await node.get(timeout=timeout))
    return frames


def test_status_frame_codec():
    frame = encode_status_frame(0x1234)
    assert frame.arbitration_id == STATUS_CAN_ID == 0x100
    assert len(frame.data) == 8
    decoded = decode_status_frame(frame.data)
    assert decoded == {"cycle": 0x1234, "running": True}
    assert decode_status_frame(b"\x00" * 8) is None


def test_arbitration_lowest_id_first_and_hold():
    async def scenario():
        bus = VirtualCANBus(frame_bus_time=0.04)
        await bus.start()
        try:
            rx = bus.attach("rx", "ecu")
            tx = bus.attach("tx", "tester")
            # 总线空闲时先入队一个高 ID，再立刻入队两个低 ID
            tx.send(CanFrame(0x7E0, b"\x01" + b"\x00" * 7))
            await asyncio.sleep(0.001)  # 让高 ID 帧先开传
            tx.send(CanFrame(0x100, b"\x10" + b"\x00" * 7))
            tx.send(CanFrame(0x7E8, b"\x20" + b"\x00" * 7))
            frames = await collect(rx, 3)
            assert [f.arbitration_id for f in frames] == [0x7E0, 0x100, 0x7E8]
            # 每帧占线 40ms：首帧投递时刻与末帧投递时刻至少差两帧时长
            assert bus.traffic[-1].ts - bus.traffic[0].ts >= 0.079
            # 流水带计划/开传时刻
            rec = bus.traffic[1]
            assert rec.started_at >= rec.scheduled_at
        finally:
            await bus.aclose()

    run(scenario())


def test_zero_hold_time_delivers_immediately_like_original():
    async def scenario():
        bus = VirtualCANBus(frame_bus_time=0.0)
        await bus.start()
        try:
            rx = bus.attach("rx", "ecu")
            tx = bus.attach("tx", "tester")
            for i in range(5):
                tx.send(CanFrame(0x7E0, bytes([i]) + b"\x00" * 7))
            frames = await collect(rx, 5, timeout=1.0)
            assert [f.data[0] for f in frames] == [0, 1, 2, 3, 4]
        finally:
            await bus.aclose()

    run(scenario())


def test_withdraw_pending_token_before_start():
    async def scenario():
        bus = VirtualCANBus(frame_bus_time=0.05)
        await bus.start()
        try:
            rx = bus.attach("rx", "ecu")
            tx = bus.attach("tx", "tester")
            first = tx.send(CanFrame(0x7E0, b"\x01" + b"\x00" * 7))
            queued = tx.send(CanFrame(0x7E1, b"\x02" + b"\x00" * 7))
            await asyncio.sleep(0.005)
            assert bus.withdraw_token(queued) is True
            assert queued.withdrawn is True
            frame = await rx.get(timeout=1.0)
            assert frame.arbitration_id == 0x7E0
            # 队列已空，再等会超时 -> 撤回的帧不会投递
            with pytest.raises(asyncio.TimeoutError):
                await rx.get(timeout=0.08)
            # 已投递的帧不可再撤
            assert bus.withdraw_token(first) is False
        finally:
            await bus.aclose()

    run(scenario())


def test_withdraw_sender_on_reset_keeps_started_frame():
    async def scenario():
        bus = VirtualCANBus(frame_bus_time=0.05)
        await bus.start()
        try:
            rx = bus.attach("rx", "ecu")
            a = bus.attach("ECU-A", "ecu")
            b = bus.attach("ECU-B", "ecu")
            ta = a.send(CanFrame(0x7E8, b"\x01" + b"\x00" * 7))
            await asyncio.sleep(0.005)  # A 的帧已开传
            tb = a.send(CanFrame(0x7E9, b"\x02" + b"\x00" * 7))  # 同节点排队中
            t_other = b.send(CanFrame(0x7E0, b"\x03" + b"\x00" * 7))
            removed = bus.withdraw_sender("ECU-A", reason="channel-A-reset")
            assert removed == 1
            assert tb.withdrawn is True and ta.withdrawn is False
            # 已开传的 A 帧照常发完，B 的帧不受影响
            frames = await collect(rx, 2)
            assert {f.arbitration_id for f in frames} == {0x7E8, 0x7E0}
        finally:
            await bus.aclose()

    run(scenario())


def test_status_node_on_time_when_bus_fast():
    async def scenario():
        bus = VirtualCANBus(frame_bus_time=0.0)
        await bus.start()
        try:
            sn = StatusNode(bus, period_ms=40)
            sn.start()
            await asyncio.sleep(0.22)
            await sn.stop()
            s = sn.snapshot()
            assert s["running"] is False
            assert s["can_id"] == "0x100"
            assert s["stats"]["planned"] >= 4
            assert s["stats"]["sent"] >= 4
            assert s["stats"]["late"] == 0
            assert s["stats"]["missed"] == 0
            assert all(h["status"] in ("on_time", "queued") for h in s["history"])
        finally:
            await bus.aclose()

    run(scenario())


def test_status_node_drop_new_policy_counts_late_and_missed():
    async def scenario():
        # 占线 120ms > 周期 60ms：持续积压，舍新帧
        bus = VirtualCANBus(frame_bus_time=0.12)
        await bus.start()
        try:
            sn = StatusNode(bus, period_ms=60, policy=DROP_NEW)
            sn.start()
            await asyncio.sleep(0.5)
            await sn.stop()
            s = sn.snapshot()
            st = s["stats"]
            assert st["missed"] >= 2
            assert st["late"] >= 1
            # 计划帧 = 已开传 + 积压漏发 + 停止时仍排队待发/撤回
            assert st["planned"] == st["sent"] + st["missed"] + s["pending"] + st["withdrawn"]
            statuses = [h["status"] for h in s["history"]]
            assert "missed" in statuses and "late" in statuses
            # 页面注明策略文案
            assert "舍新帧" in POLICY_LABELS[DROP_NEW] and s["policy_label"]
        finally:
            await bus.aclose()

    run(scenario())


def test_status_node_drop_old_policy_replaces_queued_frame():
    async def scenario():
        bus = VirtualCANBus(frame_bus_time=0.12)
        await bus.start()
        try:
            sn = StatusNode(bus, period_ms=60, policy=DROP_OLD)
            sn.start()
            await asyncio.sleep(0.5)
            await sn.stop()
            s = sn.snapshot()
            st = s["stats"]
            assert st["missed"] >= 2
            # drop_old 下漏发不计入 withdrawn；withdrawn 只统计停止撤回
            assert st["planned"] == st["sent"] + st["missed"] + s["pending"] + st["withdrawn"]
            assert any(h["status"] == "missed" for h in s["history"])
            # 待发槽始终最多 1 帧
            assert s["pending"] <= 1
            assert bus.pending_count("status-node") <= 1
        finally:
            await bus.aclose()

    run(scenario())


def test_status_node_stop_withdraws_queued_frame():
    async def scenario():
        # 占线很长，首帧开传后第二帧排队，停止时撤回第二帧
        bus = VirtualCANBus(frame_bus_time=0.3)
        await bus.start()
        try:
            sn = StatusNode(bus, period_ms=50)
            sn.start()
            await asyncio.sleep(0.36)  # 至少经历一次积压
            await sn.stop()
            s = sn.snapshot()
            # 停止后状态节点没有任何待发帧残留
            assert bus.pending_count("status-node") == 0
            assert s["pending"] == 0
            statuses = {h["status"] for h in s["history"]}
            assert "withdrawn" in statuses or "missed" in statuses
            assert s["stats"]["withdrawn"] >= 1 or s["stats"]["missed"] >= 1
        finally:
            await bus.aclose()

    run(scenario())


def test_status_node_restart_resets_counters():
    async def scenario():
        bus = VirtualCANBus(frame_bus_time=0.08)
        await bus.start()
        try:
            sn = StatusNode(bus, period_ms=40)
            sn.start()
            await asyncio.sleep(0.2)
            await sn.stop()
            assert sn.snapshot()["stats"]["planned"] > 0
            sn.start()
            s = sn.snapshot()
            assert s["stats"] == {"planned": 0, "sent": 0, "late": 0, "missed": 0, "withdrawn": 0}
            assert s["history"] == []
            await sn.stop()
        finally:
            await bus.aclose()

    run(scenario())


def test_status_node_rejects_bad_policy():
    async def scenario():
        bus = VirtualCANBus(frame_bus_time=0.0)
        await bus.start()
        try:
            with pytest.raises(ValueError):
                StatusNode(bus, policy="nope")
            sn = StatusNode(bus)
            with pytest.raises(ValueError):
                sn.configure(policy="nope")
            with pytest.raises(ValueError):
                sn.configure(period_ms=0)
        finally:
            await bus.aclose()

    run(scenario())
