"""逐块落盘的 spool 写入器（写后缓冲 + 阈值/块边界刷盘）。

诊断盒在重组 ISO-TP 报文时把有效载荷写入 ``data/spool/<run>.part``。
数据先进入内存写缓冲，达到阈值或在一个 FC 窗口结束时刷盘；
账本中的 ``pending``（已收到但未落盘）正好等于尚未刷盘的字节数。

取档失败时整个 spool 文件被删除，绝不作为残件交付；
成功后由会话把校验通过的正文提取到 records 目录。
"""
from __future__ import annotations

from pathlib import Path


class SpoolWriter:
    def __init__(self, path: Path, flush_threshold: int = 64) -> None:
        self.path = Path(path)
        self.flush_threshold = max(1, flush_threshold)
        self._fh = None
        self._buf = bytearray()
        self.bytes_written = 0

    def buffer(self, chunk: bytes) -> int:
        """追加一块载荷，返回因达到阈值而立即刷盘的字节数（可能为 0）。"""
        self._buf.extend(chunk)
        if len(self._buf) >= self.flush_threshold:
            return self.flush()
        return 0

    def flush(self) -> int:
        if not self._buf:
            return 0
        if self._fh is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("wb")
        data = bytes(self._buf)
        self._fh.write(data)
        self._fh.flush()
        self.bytes_written += len(data)
        self._buf.clear()
        return len(data)

    def close(self) -> int:
        flushed = self.flush()
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        return flushed

    def discard(self) -> None:
        """关闭并删除临时 spool（失败/取消路径）。"""
        try:
            self.close()
        finally:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
