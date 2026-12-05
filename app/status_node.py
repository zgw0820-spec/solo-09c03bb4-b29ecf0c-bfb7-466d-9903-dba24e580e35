"""负载演练：独立模拟节点的 0x100 周期状态帧。

在取档总线上额外挂一个只发不收的“状态节点”，按固定周期向
CAN ID ``0x100`` 发送 8 字节状态帧，用于台架人员观察双路取档
叠加总线负载后，周期帧能否按期上总线。

关键约束（与任务口径一致）：

- **最多保留一帧待发**：每个周期到点时，若上一帧尚未开传，
  进入“积压”处置；策略二选一并在页面注明：
  - ``drop_new``（舍新帧，默认）：本周期帧直接记为漏发，旧待发帧保留；
  - ``drop_old``（舍旧待发帧）：撤回旧帧并记漏发，新帧入队。
- **迟发判定**：帧实际开传时刻已到下一个周期计划时刻 → 迟发。
- **随时启停**：停止时撤掉该节点所有尚未开传的待发帧（不影响已开传帧，
  已开传的照常发完）；再次启动从周期号 0 重新计时。
- 所有时间基于 ``time.monotonic()`` 调度，墙钟时间仅用于页面展示。
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

from .canbus import BusToken, CanFrame, VirtualCANBus

STATUS_CAN_ID = 0x100
"""状态帧固定 CAN ID（低于取档链路的 0x7E0/0x7E1/0x7E8/0x7E9）。"""

STATUS_DLC = 8
DROP_NEW = "drop_new"
DROP_OLD = "drop_old"
POLICIES = (DROP_NEW, DROP_OLD)
POLICY_LABELS = {
    DROP_NEW: "舍新帧（积压时丢弃当前周期新帧，旧待发帧保留）",
    DROP_OLD: "舍旧帧（积压时撤回旧待发帧，新周期帧入队）",
}

HISTORY_LIMIT = 40
# 积压策略主动丢弃旧帧的撤回原因（计入漏发，不计入“停止撤回”）。
_BACKLOG_REASON = "status-backlog-drop-old"


def encode_status_frame(cycle: int, running: bool = True) -> CanFrame:
    """编码 8 字节状态帧：0x10 标记 + 周期号 u32BE + 运行标记 + 保留填充。"""
    data = bytes(
        [
            0x10,  # 状态帧 PCI 风格标记（与 ISO-TP 的 SF/FF/CF/FC 高 nibble 0..3 区分）
            (cycle >> 24) & 0xFF,
            (cycle >> 16) & 0xFF,
            (cycle >> 8) & 0xFF,
            cycle & 0xFF,
            0x01 if running else 0x00,
            0x00,
            0x00,
        ]
    )
    return CanFrame(STATUS_CAN_ID, data)


def decode_status_frame(data: bytes) -> Optional[dict]:
    if len(data) < 6 or data[0] != 0x10:
        return None
    cycle = int.from_bytes(data[1:5], "big")
    return {"cycle": cycle, "running": bool(data[5])}


@dataclass
class StatusStats:
    planned: int = 0  # 计划周期数（已到点的周期，含漏发）
    sent: int = 0  # 实际开传帧数
    late: int = 0  # 迟发次数（开传时已到下一周期）
    missed: int = 0  # 漏发次数（积压被舍）
    withdrawn: int = 0  # 停止时被撤回的未开传帧数


class StatusNode:
    """0x100 周期状态帧节点（只发不收）。"""

    def __init__(
        self,
        bus: VirtualCANBus,
        period_ms: int = 100,
        policy: str = DROP_NEW,
        history_limit: int = HISTORY_LIMIT,
    ) -> None:
        if policy not in POLICIES:
            raise ValueError(f"未知积压策略: {policy!r}（支持 {POLICIES}）")
        self.bus = bus
        self.period = max(1, int(period_ms)) / 1000.0
        self.policy = policy
        self.node = bus.attach("status-node", role="status", accept_ids=frozenset())
        self._task: Optional[asyncio.Task] = None
        self._stop_evt = asyncio.Event()
        self._pending: Optional[BusToken] = None
        self._next_due_mono = 0.0
        self._cycle = 0
        self.stats = StatusStats()
        self.history: deque[dict] = deque(maxlen=history_limit)
        self.started_at: Optional[float] = None

    # ------------------------------------------------------------- properties
    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def configure(self, period_ms: Optional[int] = None, policy: Optional[str] = None) -> None:
        """更新周期/策略；仅允许在停止状态下调整（API 层负责 409 拦截）。"""
        if period_ms is not None:
            if int(period_ms) <= 0:
                raise ValueError("状态帧周期必须为正整数毫秒")
            self.period = int(period_ms) / 1000.0
        if policy is not None:
            if policy not in POLICIES:
                raise ValueError(f"未知积压策略: {policy!r}（支持 {POLICIES}）")
            self.policy = policy

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self.running:
            return
        self._stop_evt.clear()
        self._pending = None
        self._cycle = 0
        self.stats = StatusStats()
        self.history.clear()
        self.started_at = time.time()
        now = time.monotonic()
        # 第一个周期立即到点（plan=now），便于启动后很快看到首帧。
        self._next_due_mono = now
        self._task = asyncio.create_task(self._run(), name="status-node-0x100")

    async def stop(self) -> None:
        """停止：撤掉尚未开传的待发帧；已开传的帧照常发完。"""
        if not self.running:
            self._withdraw_pending("status-stop")
            return
        self._stop_evt.set()
        task = self._task
        assert task is not None
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        self._task = None
        # 任务退出后仍可能留有一帧排队待发（最后一个周期入队、尚未开传），
        # 按要求一并撤回；已经开传的帧不在待发队列，会照常发完。
        self._withdraw_pending("status-stop")

    async def aclose(self) -> None:
        self._stop_evt.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._task = None
        self._withdraw_pending("status-stop")

    # ------------------------------------------------------------- core loop
    async def _run(self) -> None:
        while not self._stop_evt.is_set():
            now = time.monotonic()
            wait_s = self._next_due_mono - now
            if wait_s > 0:
                # 用事件合并休眠，停止时立刻醒。
                try:
                    await asyncio.wait_for(self._stop_evt.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    pass
                if self._stop_evt.is_set():
                    break
            self._on_cycle_due(time.monotonic())
            self._next_due_mono += self.period

    def _on_cycle_due(self, due_mono: float) -> None:
        cycle = self._cycle
        self._cycle += 1
        self.stats.planned += 1
        plan_wall = time.time()

        # 上一帧还没开传 → 积压，按策略处置（最多留一帧待发）。
        if self._pending is not None and not self._pending.started:
            self.stats.missed += 1
            if self.policy == DROP_NEW:
                self._append_history(
                    cycle, plan_wall, "missed",
                    note=f"积压：旧帧 cycle={self._pending.tag} 未开传，舍新帧",
                )
                return
            # drop_old：撤回旧待发帧（旧帧由撤回回调标记为漏发），
            # 新帧顶替入队；漏发计数在本处只记一次。
            old = self._pending
            self.bus.withdraw_token(old, reason=_BACKLOG_REASON)
            self._append_history(
                cycle, plan_wall, "queued",
                note=f"积压：舍旧待发帧 cycle={old.tag}，本周期帧顶替",
            )

        frame = encode_status_frame(cycle)
        token = self.node.send(
            frame,
            on_started=self._on_started,
            on_withdrawn=self._on_withdrawn,
            tag=cycle,
        )
        self._pending = token
        self._append_history(cycle, plan_wall, "queued")

    # ------------------------------------------------------------- callbacks
    def _on_started(self, token: BusToken, started_mono: float, started_wall: float) -> None:
        cycle = int(token.tag)
        self.stats.sent += 1
        # 开传时刻已到下一周期计划时刻 → 迟发。
        next_due = token.submitted_mono + self.period
        late = started_mono >= next_due
        if late:
            self.stats.late += 1
        # 把该周期的 queued 记录更新为 on_time/late。
        for row in reversed(self.history):
            if row["cycle"] == cycle and row["status"] == "queued":
                row["status"] = "late" if late else "on_time"
                row["started_at"] = started_wall
                row["latency_ms"] = round((started_mono - token.submitted_mono) * 1000, 2)
                if late:
                    row["note"] = f"开传晚于下一周期（延迟 {row['latency_ms']}ms）"
                break

    def _on_withdrawn(self, token: BusToken, reason: str) -> None:
        if self._pending is token:
            self._pending = None
        cycle = int(token.tag)
        if reason == _BACKLOG_REASON:
            # 积压策略主动舍旧：漏发已在周期处置处记账，此处只改历史状态，
            # 不重复计入 withdrawn（withdrawn 仅统计停止/复位撤回）。
            for row in reversed(self.history):
                if row["cycle"] == cycle and row["status"] == "queued":
                    row["status"] = "missed"
                    row["note"] = "积压：旧待发帧被舍（drop_old），新周期帧顶替"
                    break
            return
        self.stats.withdrawn += 1
        # 停止/复位撤回的帧此前状态是 queued（漏发已由积压路径单独记账）。
        for row in reversed(self.history):
            if row["cycle"] == cycle and row["status"] == "queued":
                row["status"] = "withdrawn"
                row["note"] = f"停止/复位撤回未开传帧（{reason}）"
                break

    def _withdraw_pending(self, reason: str) -> None:
        if self._pending is not None and not self._pending.started:
            self.bus.withdraw_token(self._pending, reason=reason)
        self._pending = None

    def _append_history(self, cycle: int, plan_wall: float, status: str, note: str = "") -> None:
        self.history.append(
            {
                "cycle": cycle,
                "planned_at": plan_wall,
                "started_at": None,
                "latency_ms": None,
                "status": status,  # queued | on_time | late | missed | withdrawn
                "note": note,
            }
        )

    # ------------------------------------------------------------- snapshot
    def snapshot(self) -> dict:
        return {
            "can_id": f"0x{STATUS_CAN_ID:03X}",
            "running": self.running,
            "period_ms": round(self.period * 1000),
            "policy": self.policy,
            "policy_label": POLICY_LABELS[self.policy],
            "started_at": self.started_at,
            "pending": 1 if (self._pending is not None and not self._pending.started) else 0,
            "stats": {
                "planned": self.stats.planned,
                "sent": self.stats.sent,
                "late": self.stats.late,
                "missed": self.stats.missed,
                "withdrawn": self.stats.withdrawn,
            },
            "history": list(self.history),
        }
