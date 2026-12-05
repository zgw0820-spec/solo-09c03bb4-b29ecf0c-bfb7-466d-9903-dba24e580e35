"""两路共享的 256 字节接收额度账本。

每路维护两个桶，均计入总额度：

- ``pending``（已收到但未落盘）：ISO-TP 载荷已经到达诊断盒、
  进入写盘缓冲，但尚未刷入 spool 文件的字节数；
- ``granted``（已准许发送但尚未收到）：诊断盒已发出 FC(CTS)、
  按本窗口 BS 预留的有效记录字节数；对应 CF 到达后，
  这部分额度等额从 ``granted`` 转移到 ``pending``。

所有方法都是同步的整数记账：调用方全部运行在同一个 asyncio
事件循环线程中，两次记账之间没有 await，因此无需加锁即可保证
“检查 + 入账”的原子性。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SessionQuota:
    pending: int = 0
    granted: int = 0

    @property
    def used(self) -> int:
        return self.pending + self.granted


@dataclass
class QuotaLedger:
    total: int = 256
    sessions: dict[str, SessionQuota] = field(default_factory=dict)

    def _q(self, cid: str) -> SessionQuota:
        q = self.sessions.get(cid)
        if q is None:
            q = SessionQuota()
            self.sessions[cid] = q
        return q

    def used_total(self) -> int:
        return sum(q.used for q in self.sessions.values())

    def remaining(self) -> int:
        return self.total - self.used_total()

    def reserve_grant(self, cid: str, n: int) -> bool:
        """发出 FC 前预留 ``n`` 字节“已准许未收到”额度。

        总额不足时拒绝（规划层应已避免；返回 False 供兜底处理）。
        """
        if n < 0:
            raise ValueError("预留字节数不能为负")
        if self.used_total() + n > self.total:
            return False
        self._q(cid).granted += n
        return True

    def on_ff_payload(self, cid: str, n: int) -> None:
        """FF 携带的首段载荷到达（此时还没有对应 grant）。"""
        self._q(cid).pending += n

    def on_cf_payload(self, cid: str, n: int) -> None:
        """CF 有效载荷到达：预留额度转为已收未落盘。"""
        q = self._q(cid)
        # 正常情况下 granted >= n；防御性夹取，避免故障注入下账目为负。
        moved = min(q.granted, n)
        q.granted -= moved
        q.pending += n

    def on_persisted(self, cid: str, n: int) -> None:
        """写盘缓冲刷入 spool：已收未落盘额度释放。"""
        q = self._q(cid)
        q.pending = max(0, q.pending - n)

    def release_session(self, cid: str) -> None:
        """终止/完成本路时归还该路全部额度（残件不交付）。"""
        self.sessions[cid] = SessionQuota()

    def snapshot(self) -> dict:
        per = {
            cid: {"pending": q.pending, "granted": q.granted, "used": q.used}
            for cid, q in sorted(self.sessions.items())
        }
        pending_total = sum(q.pending for q in self.sessions.values())
        granted_total = sum(q.granted for q in self.sessions.values())
        return {
            "total": self.total,
            "used": self.used_total(),
            "remaining": self.remaining(),
            "pending_total": pending_total,
            "granted_total": granted_total,
            "per_channel": per,
        }
