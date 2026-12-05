"""运行配置与两路控制器的通道定义。

所有时间/额度参数都可用 ``BENCH_*`` 环境变量覆盖，便于容器部署与自测。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent / "web"


@dataclass(frozen=True)
class ChannelSpec:
    """一路取档通道：一个模拟控制器，占用一对经典 CAN 11-bit ID。

    request_id 是诊断盒(测试端) -> 控制器的请求 ID，
    ISO-TP 流控帧(FC)也由诊断盒发在这个 ID 上；
    response_id 是控制器 -> 诊断盒的响应 ID（FF/CF）。
    """

    cid: str
    title: str
    controller_name: str
    request_id: int
    response_id: int
    record_target: int
    seed: int

    @property
    def request_id_hex(self) -> str:
        return f"0x{self.request_id:03X}"

    @property
    def response_id_hex(self) -> str:
        return f"0x{self.response_id:03X}"


def default_channels(settings: "Settings") -> list[ChannelSpec]:
    return [
        ChannelSpec(
            cid="A",
            title="通道 A · 左控制器",
            controller_name="ECU-A",
            request_id=0x7E0,
            response_id=0x7E8,
            record_target=settings.record_target_a,
            seed=0xA101,
        ),
        ChannelSpec(
            cid="B",
            title="通道 B · 右控制器",
            controller_name="ECU-B",
            request_id=0x7E1,
            response_id=0x7E9,
            record_target=settings.record_target_b,
            seed=0xB202,
        ),
    ]


@dataclass
class Settings:
    quota_total: int = 256
    """两路共享的接收额度（字节）。"""

    frame_timeout: float = 4.0
    """诊断盒等待下一帧（FF/CF）的超时秒数；超时仅终止本路。"""

    controller_fc_timeout: float = 5.0
    """模拟控制器等待 FC 的超时秒数。"""

    stmin_ms: int = 15
    """FC 中通告的 STmin（毫秒），控制器按此节奏发送 CF。"""

    flush_threshold: int = 64
    """写盘缓冲阈值：累计多少“已收未落盘”字节后刷一次 spool。"""

    frame_bus_time_ms: int = 0
    """每帧固定占线时长（毫秒）。0 = 即时投递（原取档方式）；
    >0 时总线每帧占住该时长，整帧发完才投递，用于负载演练仲裁观察。"""

    status_period_ms: int = 100
    """负载演练状态节点 0x100 状态帧的周期（毫秒）。"""

    status_backlog_policy: str = "drop_new"
    """状态节点积压策略：drop_new（舍新帧，默认）/ drop_old（舍旧待发帧）。"""

    record_target_a: int = 520
    record_target_b: int = 820

    data_dir: Path = Path("data")

    web_dir: Path = WEB_DIR

    @classmethod
    def from_env(cls) -> "Settings":
        def _f(name: str, default: float) -> float:
            try:
                return float(os.getenv(name, str(default)))
            except ValueError:
                return default

        def _i(name: str, default: int) -> int:
            try:
                return int(os.getenv(name, str(default)))
            except ValueError:
                return default

        return cls(
            quota_total=_i("BENCH_QUOTA_TOTAL", 256),
            frame_timeout=_f("BENCH_FRAME_TIMEOUT", 4.0),
            controller_fc_timeout=_f("BENCH_CONTROLLER_FC_TIMEOUT", 5.0),
            stmin_ms=_i("BENCH_STMIN_MS", 15),
            flush_threshold=_i("BENCH_FLUSH_THRESHOLD", 64),
            frame_bus_time_ms=_i("BENCH_FRAME_BUS_TIME_MS", 0),
            status_period_ms=_i("BENCH_STATUS_PERIOD_MS", 100),
            status_backlog_policy=os.getenv("BENCH_STATUS_BACKLOG_POLICY", "drop_new"),
            record_target_a=_i("BENCH_RECORD_A_BYTES", 520),
            record_target_b=_i("BENCH_RECORD_B_BYTES", 820),
            data_dir=Path(os.getenv("BENCH_DATA_DIR", "data")),
        )

    def ensure_dirs(self) -> None:
        (self.data_dir / "spool").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "records").mkdir(parents=True, exist_ok=True)
