"""台架取档管理器：持有虚拟总线、两台控制器、两路会话与共享额度账本。"""
from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Optional

from .canbus import VirtualCANBus
from .config import ChannelSpec, Settings, default_channels
from .controllers import SimulatedController
from .quota import QuotaLedger
from .session import ChannelSession
from .status_node import DROP_NEW, POLICIES, StatusNode


class ConflictError(RuntimeError):
    """通道当前状态不允许该操作（例如运行中重复启动）。"""


class NotFoundError(KeyError):
    """未知通道或记录文件。"""


class RetrievalManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.channels: dict[str, ChannelSpec] = {
            spec.cid: spec for spec in default_channels(settings)
        }
        self.ledger = QuotaLedger(settings.quota_total)
        self.bus: Optional[VirtualCANBus] = None
        self.controllers: dict[str, SimulatedController] = {}
        self.sessions: dict[str, ChannelSession] = {}
        self.status_node: Optional[StatusNode] = None
        self._started = False

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._started:
            return
        self.settings.ensure_dirs()
        self.bus = VirtualCANBus(
            frame_bus_time=self.settings.frame_bus_time_ms / 1000.0
        )
        await self.bus.start()
        for cid, spec in self.channels.items():
            # 诊断盒侧每路一个逻辑接收节点，只收本控制器的响应 ID。
            box_node = self.bus.attach(
                f"box-{cid}", role="tester", accept_ids={spec.response_id}
            )
            self.sessions[cid] = ChannelSession(spec, self.settings, box_node, self.ledger)
            controller = SimulatedController(
                spec, self.bus, self.settings, event_sink=self._controller_event
            )
            self.controllers[cid] = controller
            await controller.start()
        # 负载演练：独立 0x100 周期状态帧节点（默认停止，不影响原取档）。
        self.status_node = StatusNode(
            self.bus,
            period_ms=self.settings.status_period_ms,
            policy=self.settings.status_backlog_policy
            if self.settings.status_backlog_policy in POLICIES
            else DROP_NEW,
        )
        self._started = True

    async def aclose(self) -> None:
        if self.status_node is not None:
            await self.status_node.aclose()
        for session in self.sessions.values():
            await session.stop()
        for controller in self.controllers.values():
            await controller.aclose()
        if self.bus is not None:
            await self.bus.aclose()
        self._started = False

    def _controller_event(self, cid: str, level: str, message: str) -> None:
        session = self.sessions.get(cid)
        if session is not None:
            session.add_event(level, f"[控制器] {message}")

    def require_channel(self, cid: str) -> ChannelSpec:
        if cid not in self.channels:
            raise NotFoundError(f"未知通道: {cid!r}（可用 A/B）")
        return self.channels[cid]

    # ------------------------------------------------------------- operations
    async def start_channel(self, cid: str) -> dict:
        self.require_channel(cid)
        session = self.sessions[cid]
        if session.state == "running":
            raise ConflictError(f"通道 {cid} 正在取档中")
        controller = self.controllers[cid]
        await controller.cancel_transfer()
        controller.reset_faults()
        # 重取不接收前轮残帧：撤掉本路尚未开传的待发帧（已开传的照常发完），
        # 并清空诊断盒/控制器接收队列里可能残留的前轮帧。
        assert self.bus is not None
        self.bus.withdraw_sender(f"box-{cid}", reason=f"channel-{cid}-restart")
        self.bus.withdraw_sender(controller.node.name, reason=f"channel-{cid}-restart")
        session.node.drain()
        controller.node.drain()

        run_id = time.strftime("%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        session.prepare_run(run_id)
        session.task = asyncio.create_task(
            session.run(), name=f"session-{cid}-{run_id}"
        )
        return session.snapshot()

    async def start_all(self) -> list[str]:
        started: list[str] = []
        for cid in ("A", "B"):
            if self.sessions[cid].state != "running":
                await self.start_channel(cid)
                started.append(cid)
        return started

    async def reset_channel(self, cid: str) -> dict:
        self.require_channel(cid)
        session = self.sessions[cid]
        await session.stop()
        controller = self.controllers[cid]
        await controller.cancel_transfer()
        controller.reset_faults()
        # 复位一路：撤掉本路尚未开传的帧（已开传的帧照常发完），
        # 并丢弃两端接收队列里尚未处理的帧；另一路与状态节点不受影响。
        assert self.bus is not None
        self.bus.withdraw_sender(f"box-{cid}", reason=f"channel-{cid}-reset")
        self.bus.withdraw_sender(controller.node.name, reason=f"channel-{cid}-reset")
        session.node.drain()
        controller.node.drain()
        session.reset_state()
        return session.snapshot()

    async def reset_all(self) -> None:
        for cid in ("A", "B"):
            await self.reset_channel(cid)

    def trigger_fault(self, cid: str, mode: str) -> dict:
        self.require_channel(cid)
        session = self.sessions[cid]
        if session.state != "running":
            raise ConflictError(f"通道 {cid} 当前不在取档中，无法注入故障")
        controller = self.controllers[cid]
        if mode == "stall":
            controller.trigger_stall()
        elif mode == "seq":
            controller.arm_seq_fault()
        else:
            raise ValueError(f"未知故障类型: {mode!r}（支持 stall/seq）")
        return session.snapshot()

    # --------------------------------------------------------- load drill
    def _require_bus(self) -> VirtualCANBus:
        if self.bus is None:
            raise ConflictError("总线尚未启动")
        return self.bus

    def load_drill_snapshot(self) -> dict:
        assert self.status_node is not None and self.bus is not None
        snap = self.status_node.snapshot()
        snap["frame_bus_time_ms"] = self.settings.frame_bus_time_ms
        snap["bus_idle"] = self.bus._current is None  # noqa: SLF001
        snap["bus_pending"] = self.bus.pending_count()
        return snap

    def configure_load_drill(
        self,
        frame_bus_time_ms: Optional[int] = None,
        period_ms: Optional[int] = None,
        policy: Optional[str] = None,
    ) -> dict:
        bus = self._require_bus()
        assert self.status_node is not None

        def _as_int(value, name: str) -> int:
            if isinstance(value, bool):
                raise ValueError(f"{name} 必须是整数")
            try:
                return int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{name} 必须是整数毫秒值") from exc

        if frame_bus_time_ms is not None:
            frame_bus_time_ms = _as_int(frame_bus_time_ms, "每帧占线时长")
            if frame_bus_time_ms < 0 or frame_bus_time_ms > 10000:
                raise ValueError("每帧占线时长必须在 0..10000 毫秒之间")
            any_running = any(s.state == "running" for s in self.sessions.values())
            if any_running or self.status_node.running:
                raise ConflictError("取档或状态帧运行中不可修改每帧占线时长，请先复位/停止")
            self.settings.frame_bus_time_ms = frame_bus_time_ms
            bus.frame_bus_time = frame_bus_time_ms / 1000.0
        if period_ms is not None or policy is not None:
            if self.status_node.running:
                raise ConflictError("状态帧运行中不可修改周期/积压策略，请先停止状态帧")
            if period_ms is not None:
                period_ms = _as_int(period_ms, "状态帧周期")
                if period_ms <= 0:
                    raise ValueError("状态帧周期必须为正整数毫秒")
            if policy is not None and (not isinstance(policy, str) or policy not in POLICIES):
                raise ValueError(f"未知积压策略: {policy!r}（支持 {POLICIES}）")
            self.status_node.configure(period_ms=period_ms, policy=policy)
            if period_ms is not None:
                self.settings.status_period_ms = period_ms
            if policy is not None:
                self.settings.status_backlog_policy = policy
        return self.load_drill_snapshot()

    def start_status_node(self) -> dict:
        assert self.status_node is not None
        self.status_node.start()
        return self.load_drill_snapshot()

    async def stop_status_node(self) -> dict:
        assert self.status_node is not None
        await self.status_node.stop()
        return self.load_drill_snapshot()

    # ------------------------------------------------------------- snapshots
    def overview(self) -> dict:
        return {
            "service": "can-bench-retrieval",
            "quota": self.ledger.snapshot(),
            "channels": [self.sessions[cid].snapshot() for cid in ("A", "B")],
            "load_drill": self.load_drill_snapshot(),
        }

    def bus_frames(self, after: int = 0, limit: int = 200) -> list[dict]:
        assert self.bus is not None
        rows = self.bus.frames_after(after, limit=limit)
        from .isotp import describe_pci

        return [
            {
                "seq": r.seq,
                "ts": r.ts,
                "scheduled_at": r.scheduled_at,
                "started_at": r.started_at,
                "hold_ms": round((r.ts - r.started_at) * 1000, 2) if r.started_at else 0,
                "dir": r.direction,
                "sender": r.sender,
                "id": r.id_hex,
                "arbitration_id": r.arbitration_id,
                "dlc": len(r.data),
                "hex": r.hex,
                "pci": describe_pci(r.data),
            }
            for r in rows
        ]

    # ------------------------------------------------------------- records
    def records_dir(self) -> Path:
        return self.settings.data_dir / "records"

    def list_records(self) -> list[dict]:
        import json

        rdir = self.records_dir()
        if not rdir.exists():
            return []
        items: list[dict] = []
        for path in sorted(rdir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True):
            meta: dict = {}
            sidecar = path.with_suffix(".json")
            if sidecar.exists():
                try:
                    meta = json.loads(sidecar.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    meta = {}
            stat = path.stat()
            items.append(
                {
                    "name": path.name,
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                    "cid": meta.get("cid"),
                    "run_id": meta.get("run_id"),
                    "fc_count": meta.get("fc_count"),
                    "crc32": meta.get("crc32"),
                    "download_url": f"/api/records/{path.name}/download",
                }
            )
        return items

    def resolve_record(self, name: str) -> Path:
        rdir = self.records_dir().resolve()
        path = (rdir / name).resolve()
        if path.parent != rdir or path.suffix != ".log" or not path.is_file():
            raise NotFoundError(f"记录不存在: {name}")
        return path

    def channel_record_path(self, cid: str) -> Path:
        self.require_channel(cid)
        session = self.sessions[cid]
        if session.state != "complete" or session.record_path is None:
            raise NotFoundError(f"通道 {cid} 尚未收齐，没有可下载记录")
        if not session.record_path.is_file():
            raise NotFoundError(f"通道 {cid} 的记录文件丢失")
        return session.record_path
