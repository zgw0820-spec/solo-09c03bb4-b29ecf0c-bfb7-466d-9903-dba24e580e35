"""进程内全链路自测：管理器 + 虚拟总线 + 两台控制器 + ISO-TP 会话。

这些用例直接驱动 RetrievalManager（不经 HTTP），用快速时序设置，
验证：
1. 两路同时取档都能收齐超过 256B 的记录、CRC 通过、产物落盘；
2. 全程共享额度占用 never > 256，完成后归零；
3. 一路半途断流 -> 该路 timeout 失败、额度归还、无残件；
   另一路照常收齐；
4. 帧序号错误 -> 立即 seq_mismatch，仅终止本路并归还额度。
"""
import asyncio
from pathlib import Path

import pytest

from app.config import Settings
from app.manager import RetrievalManager
from app.records import build_envelope


def fast_settings(tmp_path: Path, **over) -> Settings:
    base = dict(
        quota_total=256,
        frame_timeout=0.8,
        controller_fc_timeout=0.6,
        stmin_ms=0,
        flush_threshold=64,
        record_target_a=520,
        record_target_b=820,
        data_dir=tmp_path / "data",
    )
    base.update(over)
    return Settings(**base)


async def wait_state(session, states, timeout=15.0, interval=0.02):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if session.state in states:
            return session.state
        await asyncio.sleep(interval)
    raise AssertionError(
        f"通道 {session.spec.cid} 未在 {timeout}s 内进入 {states}，"
        f"当前 state={session.state} phase={session.phase} error={session.error}"
    )


async def wait_predicate(pred, timeout=15.0, interval=0.02):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if pred():
            return True
        await asyncio.sleep(interval)
    return False


async def sample_peak(manager: RetrievalManager, stop: asyncio.Event) -> int:
    peak = 0
    while not stop.is_set():
        peak = max(peak, manager.ledger.used_total())
        await asyncio.sleep(0.004)
    return peak


def test_both_channels_complete_records_exceed_quota(tmp_path):
    async def scenario():
        settings = fast_settings(tmp_path)
        mgr = RetrievalManager(settings)
        await mgr.start()
        stop = asyncio.Event()
        sampler = asyncio.create_task(sample_peak(mgr, stop))
        try:
            await mgr.start_all()
            await wait_state(mgr.sessions["A"], {"complete", "failed"})
            await wait_state(mgr.sessions["B"], {"complete", "failed"})

            for cid in ("A", "B"):
                sess = mgr.sessions[cid]
                assert sess.state == "complete", f"{cid} 失败: {sess.error}"
                # 单份记录（信封）必须超过 256 共享额度
                assert sess.total_len > 256
                assert sess.received == sess.total_len
                # 多窗口 -> 多次流控放行
                assert sess.fc_count >= 3, f"{cid} FC 次数={sess.fc_count}"
                assert sess.record_path is not None and sess.record_path.is_file()
                # 下载产物就是确定性正文，与控制器生成的信封正文一致
                expected_envelope = build_envelope(
                    cid,
                    settings.record_target_a if cid == "A" else settings.record_target_b,
                    mgr.channels[cid].seed,
                )
                assert sess.record_path.read_bytes() == expected_envelope[13:]
                # 元数据 sidecar 存在
                assert sess.record_path.with_suffix(".json").is_file()

            stop.set()
            peak = await sampler
            assert peak <= 256, f"额度峰值 {peak} 超过 256"
            assert peak > 0
            # 完成后两路额度全部归还
            assert mgr.ledger.used_total() == 0
            assert mgr.list_records() == [
                r for r in mgr.list_records() if r["cid"] in ("A", "B")
            ] or len(mgr.list_records()) == 2
        finally:
            stop.set()
            await sampler
            await mgr.aclose()

    asyncio.run(scenario())


def test_stall_one_channel_other_continues(tmp_path):
    async def scenario():
        settings = fast_settings(tmp_path, stmin_ms=4, frame_timeout=0.7)
        mgr = RetrievalManager(settings)
        await mgr.start()
        try:
            await mgr.start_all()
            sess_a = mgr.sessions["A"]
            sess_b = mgr.sessions["B"]

            # 等 A 已进入多帧接收并放出至少一次 FC、收到若干字节后再断流
            reached = await wait_predicate(
                lambda: sess_a.state == "running"
                and sess_a.fc_count >= 1
                and sess_a.received >= 40,
                timeout=8.0,
            )
            assert reached, (
                f"A 未达到断流注入点: fc={sess_a.fc_count} recv={sess_a.received} "
                f"state={sess_a.state}"
            )
            mgr.trigger_fault("A", "stall")

            state_a = await wait_state(sess_a, {"failed"}, timeout=6.0)
            assert state_a == "failed"
            assert sess_a.error["kind"] == "timeout", sess_a.error
            # A 的额度已全部归还
            assert mgr.ledger.sessions["A"].used == 0
            assert sess_a.record_name is None
            # spool 残件已删除
            spool_files = list((settings.data_dir / "spool").glob("A-*.part"))
            assert spool_files == []

            # B 不受影响，收齐
            state_b = await wait_state(sess_b, {"complete", "failed"}, timeout=20.0)
            assert state_b == "complete", f"B 应完成，实际: {sess_b.error}"
            assert sess_b.record_path.is_file()
            assert sess_b.fc_count >= 3

            # 全局额度最终归零（A 归还 + B 完成释放）
            assert mgr.ledger.used_total() == 0
            # records 目录里只有 B 的产物，没有 A 的残件
            records = list((settings.data_dir / "records").glob("*.log"))
            assert len(records) == 1
            assert records[0].name.startswith("ECU-B-")
        finally:
            await mgr.aclose()

    asyncio.run(scenario())


def test_sequence_mismatch_aborts_only_channel(tmp_path):
    async def scenario():
        settings = fast_settings(tmp_path, stmin_ms=5, frame_timeout=1.0)
        mgr = RetrievalManager(settings)
        await mgr.start()
        try:
            await mgr.start_channel("A")
            sess_a = mgr.sessions["A"]
            armed = await wait_predicate(
                lambda: sess_a.state == "running" and sess_a.fc_count >= 1,
                timeout=8.0,
            )
            assert armed
            mgr.trigger_fault("A", "seq")

            state = await wait_state(sess_a, {"failed"}, timeout=6.0)
            assert state == "failed"
            assert sess_a.error["kind"] == "seq_mismatch", sess_a.error
            assert "序号" in sess_a.error["message"]
            assert mgr.ledger.sessions["A"].used == 0
            assert sess_a.record_path is None
            assert list((settings.data_dir / "spool").glob("A-*.part")) == []
            # 该路没有可下载记录
            with pytest.raises(Exception):
                mgr.channel_record_path("A")
        finally:
            await mgr.aclose()

    asyncio.run(scenario())


def test_start_running_conflict_and_reset(tmp_path):
    async def scenario():
        settings = fast_settings(tmp_path, stmin_ms=20)
        mgr = RetrievalManager(settings)
        await mgr.start()
        try:
            await mgr.start_channel("A")
            with pytest.raises(Exception):
                await mgr.start_channel("A")  # ConflictError
            # 复位后可以重新启动并完成
            snap = await mgr.reset_channel("A")
            assert snap["state"] == "idle"
            assert mgr.ledger.sessions["A"].used == 0
            await mgr.start_channel("A")
            await wait_state(mgr.sessions["A"], {"complete", "failed"}, timeout=15.0)
            assert mgr.sessions["A"].state == "complete"
        finally:
            await mgr.aclose()

    asyncio.run(scenario())
