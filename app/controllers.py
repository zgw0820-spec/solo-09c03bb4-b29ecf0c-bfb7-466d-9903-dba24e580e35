"""两台模拟控制器（ECU-A / ECU-B），挂在同一条虚拟 CAN 总线上。

控制器行为：
1. 在自己的请求 ID（0x7E0 / 0x7E1）上收到诊断盒的单帧取档命令后，
   用固定脚本生成一份确定性运行记录；
2. 在响应 ID（0x7E8 / 0x7E9）上先发 FF（含总长与 6 字节首段），
   然后等待诊断盒回的 FC；
3. 按 FC 的 BS 连续发送至多 BS 个 CF，SN 在整段报文内连续递增，
   帧间按 STmin 节奏休眠；一个窗口发完后等待下一个 FC，直到发完；
4. 故障注入：
   - ``stall``：立即取消本次发送任务，总线侧彻底静默，
     诊断盒等待 CF 超时 -> 仅终止本路；
   - ``seq``：下一个 CF 故意使用错误 SN，触发诊断盒序号不符中止。
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Optional

from . import isotp
from .canbus import CanFrame, VirtualCANBus
from .config import ChannelSpec, Settings
from .records import build_envelope

EventSink = Callable[[str, str, str], None]
"""事件回调：(cid, level, message)。level: info|ok|warn|error。"""


class SimulatedController:
    def __init__(
        self,
        spec: ChannelSpec,
        bus: VirtualCANBus,
        settings: Settings,
        event_sink: Optional[EventSink] = None,
    ) -> None:
        self.spec = spec
        self.settings = settings
        self.event_sink = event_sink or (lambda cid, level, msg: None)
        self.node = bus.attach(
            f"ECU-{spec.cid}",
            role="ecu",
            accept_ids={spec.request_id},
        )
        self._fc_queue: asyncio.Queue[isotp.FlowControl] = asyncio.Queue()
        self._dispatcher: Optional[asyncio.Task] = None
        self._transfer_task: Optional[asyncio.Task] = None
        # 故障状态
        self.fault: Optional[str] = None  # "stall" | "seq"
        self._seq_fault_armed = False

    # ------------------------------------------------------------------ life
    async def start(self) -> None:
        self._dispatcher = asyncio.create_task(
            self._dispatch_loop(), name=f"ecu-{self.spec.cid}-dispatch"
        )

    async def aclose(self) -> None:
        for task in (self._transfer_task, self._dispatcher):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._transfer_task, self._dispatcher):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

    def emit(self, level: str, message: str) -> None:
        self.event_sink(self.spec.cid, level, message)

    # ------------------------------------------------------------- fault API
    def trigger_stall(self) -> None:
        """模拟半途断流：标记并立即取消当前发送任务（之后总线静默）。"""
        self.fault = "stall"
        task = self._transfer_task
        if task is not None and not task.done():
            task.cancel()
        self.emit("warn", f"{self.spec.controller_name} 触发半途断流：停止发送后续帧")

    def arm_seq_fault(self) -> None:
        """让下一个 CF 使用错误序号（一次性）。"""
        self.fault = "seq"
        self._seq_fault_armed = True
        self.emit("warn", f"{self.spec.controller_name} 已准备注入帧序号错误")

    def reset_faults(self) -> None:
        self.fault = None
        self._seq_fault_armed = False
        self._drain_fc()

    async def cancel_transfer(self) -> None:
        """取消可能仍在运行的传输任务（复位/重新取档前调用）。"""
        task = self._transfer_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - 清理路径吞掉取消
                pass
        self._transfer_task = None

    def _drain_fc(self) -> None:
        while not self._fc_queue.empty():
            try:
                self._fc_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    # ------------------------------------------------------------ receive
    async def _dispatch_loop(self) -> None:
        """持续读取总线上发给本控制器的帧：取档命令或 FC。"""
        try:
            while True:
                frame = await self.node.get()
                ptype = isotp.pci_type(frame.data)
                if ptype == isotp.PCI_SF:
                    payload = isotp.parse_sf(frame.data)
                    if payload and payload[0] == isotp.REQUEST_FETCH:
                        self._start_transfer()
                elif ptype == isotp.PCI_FC:
                    self._fc_queue.put_nowait(isotp.parse_fc(frame.data))
                # 其它类型忽略（控制器不会收到 FF/CF）
        except asyncio.CancelledError:
            raise

    def _start_transfer(self) -> None:
        if self._transfer_task is not None and not self._transfer_task.done():
            return  # 已有一次传输在进行
        self.reset_faults()
        self._transfer_task = asyncio.create_task(
            self._transfer(), name=f"ecu-{self.spec.cid}-transfer"
        )

    # ------------------------------------------------------------- transfer
    async def _transfer(self) -> None:
        spec = self.spec
        msg = build_envelope(spec.cid, spec.record_target, spec.seed)
        total = len(msg)
        self._drain_fc()

        # 首帧：2 字节 PCI + 6 字节首段载荷
        self.node.send(
            CanFrame(spec.response_id, isotp.encode_ff(total, msg[:6]))
        )
        self.emit(
            "info",
            f"{spec.controller_name} 发送 FF：记录总长 {total}B（含信封），首段 6B",
        )

        sent = 6
        sn = 1  # 第一个 CF 序号为 1，整段连续
        try:
            while sent < total:
                try:
                    fc = await asyncio.wait_for(
                        self._fc_queue.get(),
                        timeout=self.settings.controller_fc_timeout,
                    )
                except asyncio.TimeoutError:
                    self.emit("error", f"{spec.controller_name} 等待 FC 超时，放弃本次发送")
                    return

                if fc.fs != isotp.FC_CTS:
                    self.emit("warn", f"收到非 CTS 流控帧 FS={fc.fs}，停止发送")
                    return

                block_frames = 0
                self.emit(
                    "info",
                    f"收到 FC(CTS)：BS={fc.bs} STmin={fc.stmin}ms，"
                    f"本窗口最多 {fc.bs} 个 CF",
                )
                while sent < total and block_frames < fc.bs:
                    if self.fault == "stall":
                        # 兜底：取消信号若未命中（理论上 cancel 已处理）
                        self.emit("warn", "断流标记生效，发送循环中止")
                        return

                    out_sn = sn
                    if self._seq_fault_armed:
                        out_sn = (sn + 1) & 0x0F  # 故意与接收端期望不符
                        self._seq_fault_armed = False
                        self.fault = None
                        self.emit(
                            "error",
                            f"注入序号错误：本应 SN={sn & 0x0F:X}，"
                            f"实际发送 SN={out_sn:X}",
                        )

                    chunk = msg[sent : sent + 7]
                    self.node.send(
                        CanFrame(spec.response_id, isotp.encode_cf(out_sn, chunk))
                    )
                    sent += len(chunk)
                    sn = (sn + 1) & 0x0F
                    block_frames += 1

                    if fc.stmin > 0:
                        await asyncio.sleep(fc.stmin_seconds)

            self.emit("ok", f"{spec.controller_name} 整份记录 {total}B 已全部发送完成")
        except asyncio.CancelledError:
            # 断流注入：任务被取消，不再发送任何帧。
            raise
