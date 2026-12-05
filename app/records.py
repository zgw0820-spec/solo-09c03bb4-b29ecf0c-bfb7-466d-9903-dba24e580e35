"""控制器运行记录的内容生成与封装/校验。

ISO-TP 重组完成后得到的报文即“记录信封”：

    偏移  长度  字段
    0     4    魔数 b"DBXR"
    4     1    控制器编号（A=0, B=1）
    5     4    正文长度 content_len（大端 u32）
    9     4    正文 CRC32（大端 u32）
    13    N    正文：确定性生成的文本运行日志（UTF-8/ASCII 行）

正文长度按目标字节数生成（实际 >= 目标），因此单份记录必然可以
超过 256 字节共享额度。内容由固定种子的 PRNG 生成，同一控制器
每次取档得到完全一致的记录，便于自测与下载比对。
"""
from __future__ import annotations

import random
import struct
import zlib
from dataclasses import dataclass

MAGIC = b"DBXR"
HEADER = struct.Struct(">4sBII")
HEADER_LEN = HEADER.size  # 13


def cid_index(cid: str) -> int:
    return 0 if cid == "A" else 1


def controller_label(cid: str) -> str:
    return f"ECU-{cid}"


def build_content(cid: str, target_bytes: int, seed: int | None = None) -> bytes:
    """生成确定性的文本运行记录正文（字节数 >= target_bytes）。"""
    if seed is None:
        seed = 0x5EED + cid_index(cid) * 7919
    rnd = random.Random(seed)
    label = controller_label(cid)

    header = (
        "========================================\n"
        " 台架诊断盒 · 控制器运行记录\n"
        f" 控制器编号: {cid} ({label})\n"
        " 总线: 本地虚拟 CAN · 经典 CAN / ISO-TP (ISO 15765-2)\n"
        f" 生成种子: {seed:#06x}\n"
        " 说明: 本记录由模拟控制器按固定脚本产生，用于取档台自测\n"
        "========================================\n"
    ).encode("utf-8")

    buf = bytearray(header)
    seq = 0
    while len(buf) < target_bytes:
        ts_ms = seq * 250 + rnd.randint(0, 40)
        rpm = 800 + rnd.randint(0, 4200)
        coolant = 62 + rnd.randint(0, 38)
        voltage = 120 + rnd.randint(0, 18) / 10.0
        state = rnd.choice(["RUN", "RUN", "RUN", "IDLE", "DIAG-OK"])
        row = (
            f"[{ts_ms:08d} ms] seq={seq:04d} rpm={rpm:04d} "
            f"coolant={coolant:03d}C ub={voltage:04.1f}V state={state}\n"
        )
        buf.extend(row.encode("ascii"))
        seq += 1

    return bytes(buf)


def build_envelope(cid: str, target_bytes: int, seed: int | None = None) -> bytes:
    content = build_content(cid, target_bytes, seed)
    crc = zlib.crc32(content) & 0xFFFFFFFF
    return HEADER.pack(MAGIC, cid_index(cid), len(content), crc) + content


@dataclass(frozen=True)
class ParsedRecord:
    cid_index: int
    content: bytes
    crc32: int


def parse_envelope(message: bytes, expected_cid: str | None = None) -> ParsedRecord:
    """校验并拆封记录；任何不一致都抛出 ValueError（调用方按完整性失败处理）。"""
    if len(message) < HEADER_LEN:
        raise ValueError(f"记录长度不足信封头: {len(message)} < {HEADER_LEN}")
    magic, cidx, content_len, crc = HEADER.unpack(message[:HEADER_LEN])
    if magic != MAGIC:
        raise ValueError(f"记录魔数不符: {magic!r}")
    if expected_cid is not None and cidx != cid_index(expected_cid):
        raise ValueError(f"控制器编号不符: 信封={cidx} 通道={cid_index(expected_cid)}")
    content = message[HEADER_LEN:]
    if len(content) != content_len:
        raise ValueError(f"正文长度不符: 头声明={content_len} 实际={len(content)}")
    actual_crc = zlib.crc32(content) & 0xFFFFFFFF
    if actual_crc != crc:
        raise ValueError(f"CRC32 校验失败: 头={crc:08X} 实际={actual_crc:08X}")
    return ParsedRecord(cid_index=cidx, content=content, crc32=crc)
