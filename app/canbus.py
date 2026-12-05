"""进程内虚拟经典 CAN 总线（带仲裁调度与固定占线时长）。

提供与真实 CAN 总线同构的最小语义：
- 经典 CAN 帧：11-bit 仲裁 ID + 0..8 字节数据；
- 所有挂接节点都能收到总线上的帧（发送者自身不收，等价于非回环模式）；
- 节点可按仲裁 ID 过滤（模拟控制器只听自己的请求/FC ID，
  诊断盒的每路会话只听对应控制器的响应 ID）；
- **仲裁调度**：节点 ``send`` 只是把帧放入待发队列；总线空闲时，
  调度器从所有待发帧中取 **CAN ID 最小** 的一帧（同 ID 按入队先后），
  占住总线 ``frame_bus_time`` 秒模拟整帧发送，**整帧发完才投递**到
  接收节点队列并记录流水；占线时长为 0 时行为退化为即时投递，
  即原取档方式。
- 待发帧在开传之前可以撤回（按发送节点或按帧）：负载演练停止状态帧、
  通道复位/重取都依赖该能力；**已经开传的帧不可撤回，照常发完**。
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
from typing import Callable, Deque, Iterable, Optional

# 待发帧生命周期回调签名（全部由调度器在事件循环线程内同步调用）。
StartedCb = Optional[Callable[["BusToken", float, float], None]]
DeliveredCb = Optional[Callable[["BusToken", float, float], None]]
WithdrawnCb = Optional[Callable[["BusToken", str], None]]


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
    role: str  # "tester"（诊断盒发出，网页记为 TX）/ "ecu" / "status"
    scheduled_at: float = 0.0  # 入队（计划发送）墙钟时刻
    started_at: float = 0.0  # 实际开传墙钟时刻；ts 为整帧发完/投递时刻

    @property
    def id_hex(self) -> str:
        return f"0x{self.arbitration_id:03X}"

    @property
    def hex(self) -> str:
        return " ".join(f"{b:02X}" for b in self.data)

    @property
    def direction(self) -> str:
        if self.role == "tester":
            return "TX"
        if self.role == "status":
            return "ST"
        return "RX"


@dataclass
class BusToken:
    """一帧已入队、尚未发完的发送凭据，可用于撤回。"""

    seq: int
    frame: CanFrame
    sender: "Node"
    submitted_mono: float
    submitted_wall: float
    bus_time: float
    on_started: StartedCb = None
    on_delivered: DeliveredCb = None
    on_withdrawn: WithdrawnCb = None
    started: bool = False
    delivered: bool = False
    withdrawn: bool = False
    tag: object = None  # 发送方自定义标记（负载演练用它关联周期号）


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

    def send(
        self,
        frame: CanFrame,
        *,
        on_started: StartedCb = None,
        on_delivered: DeliveredCb = None,
        on_withdrawn: WithdrawnCb = None,
        tag: object = None,
    ) -> BusToken:
        """把帧提交到总线待发队列（非阻塞）；返回可用于撤回的凭据。"""
        return self.bus.submit(
            frame,
            self,
            on_started=on_started,
            on_delivered=on_delivered,
            on_withdrawn=on_withdrawn,
            tag=tag,
        )  # noqa: SLF001 - 节点与总线紧耦合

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
    """单条虚拟 CAN 总线，所有节点共享；后台单任务串行仲裁调度。"""

    def __init__(self, traffic_limit: int = 500, frame_bus_time: float = 0.0) -> None:
        self._nodes: dict[str, Node] = {}
        self._seq = itertools.count(1)
        self.traffic: Deque[FrameRecord] = deque(maxlen=traffic_limit)
        self.frame_count = 0
        # 每帧固定占线时长（秒）；0 表示即时投递（原取档方式）。
        self.frame_bus_time = max(0.0, float(frame_bus_time))
        self._pending: Deque[BusToken] = deque()
        self._current: Optional[BusToken] = None
        self._wake = asyncio.Event()
        self._scheduler_task: Optional[asyncio.Task] = None
        self._closed = False

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._scheduler_task is None:
            self._closed = False
            self._scheduler_task = asyncio.create_task(
                self._scheduler_loop(), name="virtual-can-scheduler"
            )

    async def aclose(self) -> None:
        self._closed = True
        task = self._scheduler_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._scheduler_task = None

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

    # ------------------------------------------------------------- submission
    def submit(
        self,
        frame: CanFrame,
        sender: Node,
        *,
        on_started: StartedCb = None,
        on_delivered: DeliveredCb = None,
        on_withdrawn: WithdrawnCb = None,
        tag: object = None,
    ) -> BusToken:
        token = BusToken(
            seq=next(self._seq),
            frame=frame,
            sender=sender,
            submitted_mono=time.monotonic(),
            submitted_wall=time.time(),
            bus_time=self.frame_bus_time,
            on_started=on_started,
            on_delivered=on_delivered,
            on_withdrawn=on_withdrawn,
            tag=tag,
        )
        self._pending.append(token)
        self._wake.set()
        return token

    # ------------------------------------------------------------- withdrawal
    def withdraw_token(self, token: BusToken, reason: str = "withdrawn") -> bool:
        """撤回一帧尚未开传的待发帧；已开传/已投递则撤不掉，返回 False。"""
        if token.started or token.delivered or token.withdrawn:
            return False
        for i, cand in enumerate(self._pending):
            if cand is token:
                del self._pending[i]
                token.withdrawn = True
                if token.on_withdrawn is not None:
                    token.on_withdrawn(token, reason)
                return True
        return False

    def withdraw_sender(self, sender_name: str, reason: str = "channel-reset") -> int:
        """撤回某发送节点全部尚未开传的待发帧，返回撤回帧数。

        已经开传（``_current``）的帧不在待发队列里，天然不受影响、照常发完。
        """
        kept: Deque[BusToken] = deque()
        removed = 0
        while self._pending:
            token = self._pending.popleft()
            if token.sender.name == sender_name and not token.started:
                token.withdrawn = True
                removed += 1
                if token.on_withdrawn is not None:
                    token.on_withdrawn(token, reason)
            else:
                kept.append(token)
        self._pending = kept
        return removed

    def pending_count(self, sender_name: Optional[str] = None) -> int:
        if sender_name is None:
            return len(self._pending)
        return sum(1 for t in self._pending if t.sender.name == sender_name)

    # ------------------------------------------------------------- scheduler
    async def _scheduler_loop(self) -> None:
        try:
            while not self._closed:
                # 等待至少一帧待发；事件在 submit/撤回时置位。
                await self._wake.wait()
                self._wake.clear()
                while self._pending:
                    # 仲裁：待发帧中 CAN ID 最小者先发；同 ID 先入队先发。
                    token = min(self._pending, key=lambda t: (t.frame.arbitration_id, t.seq))
                    self._pending.remove(token)
                    self._current = token
                    token.started = True
                    started_mono = time.monotonic()
                    started_wall = time.time()
                    if token.on_started is not None:
                        token.on_started(token, started_mono, started_wall)
                    if token.bus_time > 0:
                        # 固定占线时长：整帧发完前不投递，总线也不接下一帧。
                        await asyncio.sleep(token.bus_time)
                    self._current = None
                    self._deliver(token, started_mono, started_wall)
        except asyncio.CancelledError:
            raise

    def _deliver(self, token: BusToken, started_mono: float, started_wall: float) -> None:
        frame = token.frame
        now = time.time()
        record = FrameRecord(
            seq=token.seq,
            ts=now,
            arbitration_id=frame.arbitration_id,
            data=frame.data,
            sender=token.sender.name,
            role=token.sender.role,
            scheduled_at=token.submitted_wall,
            started_at=started_wall,
        )
        self.traffic.append(record)
        self.frame_count += 1
        token.delivered = True
        for node in self._nodes.values():
            if node is token.sender:
                continue  # 非回环：发送节点不收自己的帧
            if node.accept_ids is not None and frame.arbitration_id not in node.accept_ids:
                continue
            node.queue.put_nowait(frame)
        if token.on_delivered is not None:
            token.on_delivered(token, time.monotonic(), now)

    # ------------------------------------------------------------- traffic
    def frames_after(self, seq: int, limit: int = 200) -> list[FrameRecord]:
        rows = [r for r in self.traffic if r.seq > seq]
        if limit and len(rows) > limit:
            rows = rows[-limit:]
        return rows

    def snapshot_traffic(self, limit: int = 120) -> list[FrameRecord]:
        rows = list(self.traffic)
        return rows[-limit:] if limit else rows
