"""单路取档会话：诊断盒侧的 ISO-TP 接收状态机。

每个 ChannelSession 对应一台控制器、一个过滤后的 CAN 节点队列，
由 RetrievalManager 在启动时创建、在每次取档时复用。
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from pathlib import Path
from typing import Optional

from . import isotp, records
from .canbus import CanFrame, Node
from .config import ChannelSpec, Settings
from .quota import QuotaLedger
from .spool import SpoolWriter


def _clock() -> str:
    return time.strftime("%H:%M:%S") + f".{int((time.time() % 1) * 1000):03d}"


class ChannelSession:
    def __init__(
        self,
        spec: ChannelSpec,
        settings: Settings,
        node: Node,
        ledger: QuotaLedger,
    ) -> None:
        self.spec = spec
        self.settings = settings
        self.node = node
        self.ledger = ledger

        self.task: Optional[asyncio.Task] = None

        # 运行状态
        self.state: str = "idle"  # idle | running | complete | failed
        self.phase: str = "未启动"
        self.run_id: Optional[str] = None
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None

        # ISO-TP 重组进度
        self.total_len: Optional[int] = None
        self.received: int = 0
        self.reasm = bytearray()
        self.expected_sn: int = 1
        self.fc_count: int = 0
        self.block_bs: int = 0
        self.cf_in_block: int = 0

        # 产物
        self.spool: Optional[SpoolWriter] = None
        self.record_path: Optional[Path] = None
        self.record_name: Optional[str] = None
        self.error: Optional[dict] = None

        self.events: deque[dict] = deque(maxlen=60)

    # ----------------------------------------------------------- events / UI
    def add_event(self, level: str, message: str) -> None:
        self.events.append({"t": _clock(), "level": level, "msg": message})

    def snapshot(self) -> dict:
        q = self.ledger.sessions.get(self.spec.cid)
        quota = q and {"pending": q.pending, "granted": q.granted, "used": q.used} or {
            "pending": 0,
            "granted": 0,
            "used": 0,
        }
        total = self.total_len or 0
        return {
            "cid": self.spec.cid,
            "title": self.spec.title,
            "controller_name": self.spec.controller_name,
            "request_id": self.spec.request_id_hex,
            "response_id": self.spec.response_id_hex,
            "state": self.state,
            "phase": self.phase,
            "run_id": self.run_id,
            "total_len": self.total_len,
            "received": self.received,
            "progress": (self.received / total) if total else 0.0,
            "fc_count": self.fc_count,
            "quota": quota,
            "error": self.error,
            "download_url": (
                f"/api/channels/{self.spec.cid}/download"
                if self.state == "complete" and self.record_name
                else None
            ),
            "record_name": self.record_name,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "events": list(self.events),
        }

    # ------------------------------------------------------------- lifecycle
    def prepare_run(self, run_id: str) -> None:
        """新一轮取档前重置全部瞬态。"""
        self.run_id = run_id
        self.state = "running"
        self.phase = "发送取档请求"
        self.started_at = time.time()
        self.finished_at = None
        self.total_len = None
        self.received = 0
        self.reasm = bytearray()
        self.expected_sn = 1
        self.fc_count = 0
        self.block_bs = 0
        self.cf_in_block = 0
        self.record_path = None
        self.record_name = None
        self.error = None
        self.events.clear()
        self.node.drain()
        spool_path = (
            self.settings.data_dir
            / "spool"
            / f"{self.spec.cid}-{run_id}.part"
        )
        self.spool = SpoolWriter(spool_path, self.settings.flush_threshold)
        self.add_event("info", f"开始取档 run={run_id}，共享额度 {self.settings.quota_total}B")

    async def stop(self) -> None:
        """取消运行任务（复位/关闭时）；清理在 run 的取消分支完成。"""
        task = self.task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - 复位路径吞掉取消/异常
                pass
        self.task = None

    def reset_state(self) -> None:
        self.state = "idle"
        self.phase = "未启动"
        self.run_id = None
        self.started_at = None
        self.finished_at = None
        self.total_len = None
        self.received = 0
        self.reasm = bytearray()
        self.expected_sn = 1
        self.fc_count = 0
        self.block_bs = 0
        self.cf_in_block = 0
        self.record_path = None
        self.record_name = None
        self.error = None
        self.events.clear()
        if self.spool is not None:
            self.spool.discard()
            self.spool = None
        self.ledger.release_session(self.spec.cid)

    # ------------------------------------------------------------------ run
    async def run(self) -> None:
        try:
            await self._run_inner()
        except asyncio.CancelledError:
            # 复位/关停：归还额度、删除残件 spool 后向上抛出。
            self._discard_spool()
            self.ledger.release_session(self.spec.cid)
            raise
        except asyncio.TimeoutError:
            await self._fail(
                "timeout",
                f"等待 CAN 帧超时（{self.settings.frame_timeout:g}s 内没有收到后续帧）；"
                "判定半路断流，仅终止本路并归还额度，不交付残件",
            )
        except isotp.SequenceError as exc:
            await self._fail(
                "seq_mismatch",
                f"帧序号不符：{exc}；仅终止本路并归还额度，不交付残件",
            )
        except Exception as exc:  # noqa: BLE001 - 任何协议/IO 异常都只杀本路
            await self._fail(
                "protocol",
                f"取档过程异常：{type(exc).__name__}: {exc}；仅终止本路并归还额度",
            )

    async def _run_inner(self) -> None:
        spec = self.spec
        request = isotp.encode_sf(bytes([isotp.REQUEST_FETCH]))
        self.node.send(CanFrame(spec.request_id, request))
        self.add_event(
            "info",
            f"发送取档请求 SF(cmd=0x{isotp.REQUEST_FETCH:02X}) "
            f"ID={spec.request_id_hex}",
        )
        self.phase = "等待控制器首帧 FF"

        while self.state == "running":
            frame = await self.node.get(timeout=self.settings.frame_timeout)
            if frame.arbitration_id != spec.response_id:
                continue
            ptype = isotp.pci_type(frame.data)
            if ptype == isotp.PCI_FF:
                await self._handle_ff(frame)
            elif self.total_len is None:
                # 新一轮取档尚未收到本 run 的 FF：此帧只能是复位/重取时
                # 已开传、复位后才投递到本节点的前轮残帧（总线全局 FIFO
                # 保证新 SF/FF 之前所有在途旧帧都已落地）。重取不接收残帧，
                # 直接丢弃并继续等本轮 FF。
                self.add_event(
                    "warn",
                    f"丢弃本轮 FF 之前的前轮残帧（PCI=0x{ptype:X} "
                    f"ID={spec.response_id_hex}），不参与重组",
                )
                continue
            elif ptype == isotp.PCI_CF:
                await self._handle_cf(frame)
            elif ptype == isotp.PCI_SF:
                # 本台架记录一定多帧；保留单帧完整报文的兜底路径。
                payload = isotp.parse_sf(frame.data)
                self.reasm = bytearray(payload)
                self.received = len(payload)
                self.total_len = len(payload)
                await self._finish_if_complete()
            else:
                self.add_event("warn", f"收到非预期 PCI 类型 0x{ptype:X}，已忽略")

    # ------------------------------------------------------------- FF / FC
    async def _handle_ff(self, frame: CanFrame) -> None:
        total, first6 = isotp.parse_ff(frame.data)
        if total < records.HEADER_LEN:
            raise isotp.IsoTpError(f"FF 声明总长 {total} 小于记录信封头 {records.HEADER_LEN}")
        self.total_len = total
        self.reasm = bytearray(first6)
        self.received = len(first6)

        self.ledger.on_ff_payload(self.spec.cid, len(first6))
        flushed = self.spool.buffer(first6) if self.spool else 0
        if flushed:
            self.ledger.on_persisted(self.spec.cid, flushed)

        self.add_event(
            "info",
            f"收到 FF：整段 {total}B，首段 6B 已收（累计 {self.received}/{total}）",
        )
        await self._send_window_fc()

    async def _send_window_fc(self) -> None:
        assert self.total_len is not None
        cid = self.spec.cid
        remaining = self.total_len - self.received
        snap = self.ledger.snapshot()
        available = snap["total"] - snap["used"]
        q = self.ledger.sessions.get(cid)
        self_used = q.used if q else 0

        bs, grant_bytes = isotp.plan_fc_window(
            remaining=remaining,
            available=available,
            self_used=self_used,
            quota_total=self.settings.quota_total,
        )
        if bs <= 0 or grant_bytes <= 0:
            raise isotp.IsoTpError("共享额度不足以开出新的 FC 窗口")
        if not self.ledger.reserve_grant(cid, grant_bytes):
            raise isotp.IsoTpError(f"额度预留被账本拒绝（需 {grant_bytes}B）")

        self.block_bs = bs
        self.cf_in_block = 0
        fc_bytes = isotp.encode_fc(bs=bs, stmin_ms=self.settings.stmin_ms)
        self.node.send(CanFrame(self.spec.request_id, fc_bytes))
        self.fc_count += 1
        self.phase = f"接收 CF 窗口（BS={bs}，预留 {grant_bytes}B）"
        self.add_event(
            "ok",
            f"第 {self.fc_count} 次流控放行 → 发送 FC(CTS) "
            f"ID={self.spec.request_id_hex} BS={bs} STmin={self.settings.stmin_ms}ms；"
            f"本窗口预留 {grant_bytes}B（已准许未收到），"
            f"全局额度已用 {self.ledger.used_total()}/{self.settings.quota_total}B",
        )

    # ------------------------------------------------------------- CF
    async def _handle_cf(self, frame: CanFrame) -> None:
        cid = self.spec.cid
        sn = isotp.parse_cf_sn(frame.data)
        if sn != self.expected_sn:
            raise isotp.SequenceError(
                f"{self.spec.controller_name} CF 序号期望 "
                f"SN={self.expected_sn & 0x0F:X}，实际收到 SN={sn:X}"
            )
        self.expected_sn = (self.expected_sn + 1) & 0x0F

        assert self.total_len is not None
        valid = min(7, self.total_len - self.received)
        if valid <= 0:
            raise isotp.IsoTpError("收到超出声明总长的 CF 载荷")
        chunk = bytes(frame.data[1 : 1 + valid])

        # 额度流转：grant -> received-pending
        self.ledger.on_cf_payload(cid, len(chunk))
        self.reasm.extend(chunk)
        self.received += len(chunk)
        self.cf_in_block += 1

        if self.spool is not None:
            flushed = self.spool.buffer(chunk)
            if flushed:
                self.ledger.on_persisted(cid, flushed)

        self.phase = f"接收连续帧（{self.received}/{self.total_len}B）"
        if self.received % 70 < 7 or self.received >= (self.total_len or 0):
            self.add_event(
                "info",
                f"收到 CF SN={sn:X} +{len(chunk)}B，进度 {self.received}/{self.total_len}B",
            )

        if self.received >= self.total_len:
            await self._finish_if_complete()
            return

        if self.cf_in_block >= self.block_bs:
            # 一个 FC 窗口收满：把本块已收载荷刷盘，释放 pending，再申请下一窗口。
            if self.spool is not None:
                n = self.spool.flush()
                if n:
                    self.ledger.on_persisted(cid, n)
            self.add_event(
                "info",
                f"窗口 {self.block_bs} 个 CF 收满并落盘，"
                f"已收 {self.received}/{self.total_len}B，申请下一 FC",
            )
            await self._send_window_fc()

    # ----------------------------------------------------- completion / fail
    async def _finish_if_complete(self) -> None:
        assert self.total_len is not None
        if self.received < self.total_len:
            return
        if self.spool is not None:
            n = self.spool.flush()
            if n:
                self.ledger.on_persisted(self.spec.cid, n)
            self.spool.close()
        try:
            parsed = records.parse_envelope(bytes(self.reasm), expected_cid=self.spec.cid)
        except ValueError as exc:
            await self._fail("integrity", f"记录完整性校验失败：{exc}；不交付残件")
            return

        assert self.run_id is not None
        record_name = f"{self.spec.controller_name}-{self.run_id}.log"
        record_path = self.settings.data_dir / "records" / record_name
        record_path.parent.mkdir(parents=True, exist_ok=True)
        record_path.write_bytes(parsed.content)
        meta = {
            "cid": self.spec.cid,
            "controller": self.spec.controller_name,
            "run_id": self.run_id,
            "record_name": record_name,
            "total_isotp_bytes": self.total_len,
            "content_bytes": len(parsed.content),
            "crc32": f"{parsed.crc32:08X}",
            "fc_count": self.fc_count,
            "request_id": self.spec.request_id_hex,
            "response_id": self.spec.response_id_hex,
            "finished_at": time.time(),
        }
        record_path.with_suffix(".json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # spool 是中间产物，成功后删除（交付物是 records 下校验过的正文）。
        self._discard_spool()

        self.record_path = record_path
        self.record_name = record_name
        self.state = "complete"
        self.phase = "收齐并校验通过，可下载"
        self.finished_at = time.time()
        self.ledger.release_session(self.spec.cid)  # 成功后额度归零，可供下次取档
        self.add_event(
            "ok",
            f"记录收齐：正文 {len(parsed.content)}B + 信封 {records.HEADER_LEN}B，"
            f"CRC32={parsed.crc32:08X} 通过；共 {self.fc_count} 次流控放行；"
            f"已落盘 {record_name}，提供下载",
        )

    async def _fail(self, kind: str, message: str) -> None:
        if self.state == "complete":
            return
        self.state = "failed"
        self.phase = "本路已终止"
        self.finished_at = time.time()
        self.error = {"kind": kind, "message": message, "at": _clock()}
        self.add_event("error", message)
        self._discard_spool()
        self.ledger.release_session(self.spec.cid)
        self.add_event("warn", "本路额度已全部归还，另一路不受影响")

    def _discard_spool(self) -> None:
        if self.spool is not None:
            self.spool.discard()
            self.spool = None
