"""进程内虚拟经典 CAN 总线。

提供与真实 CAN 总线同构的最小语义：
- 经典 CAN 帧：11-bit 仲裁 ID + 0..8 字节数据；
- 所有挂接节点都能收到总线上的帧（发送者自身不收，等价于非回环模式）；
- 节点可按仲裁 ID 过滤（模拟控制器只听自己的请求/FC ID，
  诊断盒的每路会话只听对应控制器的响应 ID）；
- 总线保留最近若干帧的流水，供网页“CAN 报文监视”与自测核对。

这是软件虚拟总线（帧级），不依赖 Linux vcan / SocketCAN，
因此在普通容器与 CI 中无需特权即可运行。
"""
from __future__ import annotations

import asyncio
import itertools
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Iterable, Optional


@dataclass(frozen=True)
class CanFrame:
    arbitration_id: int
    data: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.arbitration_id, int) or not 0 <= self.arbitration_id <= 0x7FF:
            raise ValueError("经典 CAN 仲裁 ID 必须是 0..0x7FF 的 11-bit 值")
        if not isinstance(self.data, (bytes, bytearray)) or not 0 <= len(self.data) <= 8:
            raise ValueError("经典 CAN 数据场长度必须为 0..8 字节")
        object.__setattr__(self, "data", bytes(self.data))


@dataclass(frozen=True)
class FrameRecord:
    seq: int
    ts: float
    arbitration_id: int
    data: bytes
    sender: str
    role: str  # "tester"（诊断盒发出，网页记为 TX）或 "ecu"（控制器发出，记为 RX）

    @property
    def id_hex(self) -> str:
        return f"0x{self.arbitration_id:03X}"

    @property
    def hex(self) -> str:
        return " ".join(f"{b:02X}" for b in self.data)

    @property
    def direction(self) -> str:
        return "TX" if self.role == "tester" else "RX"


class Node:
    """总线上的一个节点（一个 CAN 控制器端点）。"""

    def __init__(
        self,
        bus: "VirtualCANBus",
        name: str,
        role: str,
        accept_ids: Optional[Iterable[int]] = None,
    ) -> None:
        self.bus = bus
        self.name = name
        self.role = role
        self.accept_ids = frozenset(accept_ids) if accept_ids is not None else None
        self.queue: asyncio.Queue[CanFrame] = asyncio.Queue()

    def send(self, frame: CanFrame) -> None:
        self.bus._publish(frame, self)  # noqa: SLF001 - 总线内部投递

    async def get(self, timeout: Optional[float] = None) -> CanFrame:
        if timeout is None:
            return await self.queue.get()
        return await asyncio.wait_for(self.queue.get(), timeout=timeout)

    def drain(self) -> int:
        """清空尚未处理的帧，返回丢弃数量（新一轮取档前调用）。"""
        n = 0
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
                n += 1
            except asyncio.QueueEmpty:
                break
        return n


class VirtualCANBus:
    """单条虚拟 CAN 总线，所有节点共享。"""

    def __init__(self, traffic_limit: int = 500) -> None:
        self._nodes: dict[str, Node] = {}
        self._seq = itertools.count(1)
        self.traffic: Deque[FrameRecord] = deque(maxlen=traffic_limit)
        self.frame_count = 0

    def attach(
        self,
        name: str,
        role: str,
        accept_ids: Optional[Iterable[int]] = None,
    ) -> Node:
        if name in self._nodes:
            raise ValueError(f"节点 {name!r} 已挂接")
        node = Node(self, name, role, accept_ids)
        self._nodes[name] = node
        return node

    def _publish(self, frame: CanFrame, sender: Node) -> None:
        record = FrameRecord(
            seq=next(self._seq),
            ts=time.time(),
            arbitration_id=frame.arbitration_id,
            data=frame.data,
            sender=sender.name,
            role=sender.role,
        )
        self.traffic.append(record)
        self.frame_count += 1
        for node in self._nodes.values():
            if node is sender:
                continue  # 非回环：发送节点不收自己的帧
            if node.accept_ids is not None and frame.arbitration_id not in node.accept_ids:
                continue
            node.queue.put_nowait(frame)

    def frames_after(self, seq: int, limit: int = 200) -> list[FrameRecord]:
        rows = [r for r in self.traffic if r.seq > seq]
        if limit and len(rows) > limit:
            rows = rows[-limit:]
        return rows

    def snapshot_traffic(self, limit: int = 120) -> list[FrameRecord]:
        rows = list(self.traffic)
        return rows[-limit:] if limit else rows
