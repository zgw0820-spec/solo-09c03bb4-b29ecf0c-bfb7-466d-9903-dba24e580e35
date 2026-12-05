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
        self._started = False

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._started:
            return
        self.settings.ensure_dirs()
        self.bus = VirtualCANBus()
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
        self._started = True

    async def aclose(self) -> None:
        for session in self.sessions.values():
            await session.stop()
        for controller in self.controllers.values():
            await controller.aclose()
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

    # ------------------------------------------------------------- snapshots
    def overview(self) -> dict:
        return {
            "service": "can-bench-retrieval",
            "quota": self.ledger.snapshot(),
            "channels": [self.sessions[cid].snapshot() for cid in ("A", "B")],
        }

    def bus_frames(self, after: int = 0, limit: int = 200) -> list[dict]:
        assert self.bus is not None
        rows = self.bus.frames_after(after, limit=limit)
        from .isotp import describe_pci

        return [
            {
                "seq": r.seq,
                "ts": r.ts,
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
