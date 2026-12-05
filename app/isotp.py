"""经典 CAN 上的 ISO-TP（ISO 15765-2）帧编解码与流控窗口规划。

只实现本台架需要的经典 CAN（8 字节数据场）多帧子集：
- 单帧 SF：PCI 高 nibble = 0，低 nibble = 首字节载荷长度（<=7）；
- 首帧 FF：PCI 高 nibble = 1，随后 12 bit 为整段报文长度（<=4095），
  FF 携带 6 字节载荷；
- 连续帧 CF：PCI 高 nibble = 2，低 nibble 为序号 SN（0..15 循环，
  整段报文内连续递增，跨 FC 窗口不复位），每帧携带 7 字节；
- 流控帧 FC：PCI 高 nibble = 3，FS=0 表示 CTS，第 2 字节 BS 为
  每个 FC 允许发送的 CF 数，第 3 字节 STmin 为帧间最小间隔（毫秒）。

所有帧均按 8 字节 DLC 发出，不足部分用填充字节补齐；
接收方只按整段长度取有效载荷，忽略填充。
"""
from __future__ import annotations

from dataclasses import dataclass

CAN_DLC = 8
PAD_BYTE = 0x00

PCI_SF = 0x0
PCI_FF = 0x1
PCI_CF = 0x2
PCI_FC = 0x3

FC_CTS = 0
FC_WAIT = 1
FC_OVFLW = 2

REQUEST_FETCH = 0x01
"""应用层取档请求载荷：单字节命令 0x01 = 取回运行记录。"""


class IsoTpError(ValueError):
    """ISO-TP 协议错误基类。"""


class SequenceError(IsoTpError):
    """CF 序号与期望不符。"""


@dataclass(frozen=True)
class FlowControl:
    fs: int
    bs: int
    stmin: int

    @property
    def stmin_seconds(self) -> float:
        # 本台架只使用 0x00..0x7F 的毫秒编码。
        return float(self.stmin) / 1000.0


def _pad8(body: bytes) -> bytes:
    if len(body) > CAN_DLC:
        raise IsoTpError(f"ISO-TP 帧体超过 {CAN_DLC} 字节: {len(body)}")
    return body + bytes([PAD_BYTE]) * (CAN_DLC - len(body))


def encode_sf(payload: bytes) -> bytes:
    if len(payload) > 7:
        raise IsoTpError("单帧载荷不能超过 7 字节")
    return _pad8(bytes([(PCI_SF << 4) | len(payload)]) + payload)


def encode_ff(message_len: int, first6: bytes) -> bytes:
    if not 0 <= message_len <= 0x0FFF:
        raise IsoTpError("经典 CAN FF 的 12-bit 长度只能表示 0..4095")
    if len(first6) != 6:
        raise IsoTpError("FF 必须携带恰好 6 字节首段载荷")
    pci = bytes([(PCI_FF << 4) | ((message_len >> 8) & 0x0F), message_len & 0xFF])
    return _pad8(pci + first6)


def encode_cf(sn: int, payload: bytes) -> bytes:
    """编码连续帧；最后一帧的有效载荷可短于 7 字节，其余为填充。"""
    if len(payload) > 7:
        raise IsoTpError("CF 载荷不能超过 7 字节")
    body = payload + bytes([PAD_BYTE]) * (7 - len(payload))
    return bytes([(PCI_CF << 4) | (sn & 0x0F)]) + body


def encode_fc(bs: int, stmin_ms: int, fs: int = FC_CTS) -> bytes:
    if not 0 <= bs <= 0xFF:
        raise IsoTpError("BS 必须在 0..255")
    if not 0 <= stmin_ms <= 0x7F:
        raise IsoTpError("本实现 STmin 使用 0..127 毫秒编码")
    return _pad8(bytes([(PCI_FC << 4) | (fs & 0x0F), bs & 0xFF, stmin_ms & 0xFF]))


def pci_type(data: bytes) -> int:
    if not data:
        raise IsoTpError("空 CAN 帧")
    return data[0] >> 4


def parse_sf(data: bytes) -> bytes:
    length = data[0] & 0x0F
    if length > 7 or len(data) < 1 + length:
        raise IsoTpError("SF 长度字段非法")
    return bytes(data[1 : 1 + length])


def parse_ff(data: bytes) -> tuple[int, bytes]:
    total = ((data[0] & 0x0F) << 8) | data[1]
    return total, bytes(data[2:8])


def parse_cf_sn(data: bytes) -> int:
    return data[0] & 0x0F


def parse_fc(data: bytes) -> FlowControl:
    return FlowControl(fs=data[0] & 0x0F, bs=data[1], stmin=data[2])


def describe_pci(data: bytes) -> str:
    """供网页报文监视使用的人类可读 PCI 描述。"""
    if not data:
        return "空帧"
    # 负载演练状态帧（0x100）：首字节 0x10 为状态帧标记，随后 4 字节周期号。
    if data[0] == 0x10 and len(data) >= 6:
        cycle = int.from_bytes(data[1:5], "big")
        return f"STATUS 0x100 cycle={cycle} run={data[5]}"
    ptype = data[0] >> 4
    if ptype == PCI_SF:
        return f"SF len={data[0] & 0x0F}"
    if ptype == PCI_FF:
        total, _ = parse_ff(data)
        return f"FF total={total}"
    if ptype == PCI_CF:
        return f"CF SN={data[0] & 0x0F}"
    if ptype == PCI_FC:
        fc = parse_fc(data)
        fs_name = {0: "CTS", 1: "WAIT", 2: "OVFLW"}.get(fc.fs, f"FS={fc.fs}")
        return f"FC {fs_name} BS={fc.bs} STmin={fc.stmin}ms"
    return f"PCI=0x{data[0]:02X}"


def plan_fc_window(
    *,
    remaining: int,
    available: int,
    self_used: int,
    quota_total: int,
    fair_share: float = 0.5,
) -> tuple[int, int]:
    """根据共享额度规划下一个 FC 窗口。

    返回 ``(bs, grant_bytes)``：
    - ``bs``：FC 中允许控制器发送的 CF 帧数；
    - ``grant_bytes``：本次放行实际预留的有效记录字节数
      （“已准许发送但尚未收到”的额度）。

    公平性约束：单路在任意时刻的占用（已收未落盘 + 已准许未收到）
    不超过 ``quota_total * fair_share``（256 时即 128B）。
    这样即使一路在窗口中途断流并占满预留直到超时，另一路仍有
    至少一半额度可以继续开窗口，不会被饿死。
    """
    if remaining <= 0:
        return 0, 0

    fair_cap = int(quota_total * fair_share)
    session_headroom = max(0, fair_cap - self_used)
    # 本窗口最多可预留的有效字节数（同时受剩余报文、全局空闲、本路公平切片约束）。
    grant_cap = min(remaining, max(0, available), session_headroom)

    if remaining <= 7:
        # 只剩最后一个短 CF：BS=1，按实际剩余字节预留。
        return 1, remaining

    frames_for_all = (remaining + 6) // 7  # ceil(remaining / 7)
    if grant_cap >= remaining:
        # 额度足以在本窗口收完整个剩余报文（末帧可为短帧）。
        return frames_for_all, remaining

    # 额度只能覆盖若干个满 7B 的 CF。
    bs = max(1, grant_cap // 7)
    return bs, bs * 7
