"""ISO-TP 帧编解码与窗口规划的纯单元测试。"""
import pytest

from app import isotp
from app.records import HEADER_LEN


def test_sf_roundtrip_and_padding():
    frame = isotp.encode_sf(b"\x01")
    assert len(frame) == 8
    assert frame[0] == 0x01  # PCI type 0 + length 1
    assert isotp.parse_sf(frame) == b"\x01"
    assert isotp.describe_pci(frame) == "SF len=1"

    payload = b"hello"
    frame5 = isotp.encode_sf(payload)
    assert frame5[0] == 0x05
    assert isotp.parse_sf(frame5) == payload
    assert frame5[7] == isotp.PAD_BYTE  # 填充


def test_sf_too_long_rejected():
    with pytest.raises(isotp.IsoTpError):
        isotp.encode_sf(b"x" * 8)


def test_ff_encode_parse():
    total = 525
    first6 = bytes(range(6))
    frame = isotp.encode_ff(total, first6)
    assert len(frame) == 8
    assert frame[0] >> 4 == isotp.PCI_FF
    assert frame[0] & 0x0F == (total >> 8) & 0x0F  # 0
    assert frame[1] == total & 0xFF  # 0x0D
    parsed_total, payload = isotp.parse_ff(frame)
    assert parsed_total == total
    assert payload == first6
    assert isotp.describe_pci(frame) == "FF total=525"


def test_ff_max_classic_length():
    frame = isotp.encode_ff(4095, b"abcdef")
    total, _ = isotp.parse_ff(frame)
    assert total == 4095


def test_cf_sequence_wrap_and_short_last():
    f1 = isotp.encode_cf(1, b"1234567")
    assert f1[0] == 0x21
    assert isotp.parse_cf_sn(f1) == 1
    f15 = isotp.encode_cf(15, b"abcdefg")
    assert isotp.parse_cf_sn(f15) == 15
    f0 = isotp.encode_cf(0, b"zz")  # 最后一帧短载荷 + 填充
    assert f0[0] == 0x20
    assert f0[1:3] == b"zz"
    assert f0[3:8] == bytes(5)


def test_fc_encode():
    fc = isotp.encode_fc(bs=17, stmin_ms=15)
    assert fc[:3] == bytes([0x30, 17, 15])
    assert isotp.parse_fc(fc) == isotp.FlowControl(fs=0, bs=17, stmin=15)
    assert isotp.describe_pci(fc) == "FC CTS BS=17 STmin=15ms"
    assert abs(isotp.parse_fc(fc).stmin_seconds - 0.015) < 1e-9


def test_plan_first_window_for_525_byte_record():
    # 总报文 525B（=13 信封头 + 512 正文量级），FF 已带走 6B，
    # 第一路、无其它占用、自身 pending=6：
    remaining = 525 - 6
    bs, grant = isotp.plan_fc_window(
        remaining=remaining,
        available=256,
        self_used=6,
        quota_total=256,
    )
    # 公平切片 128 - 6 = 122 -> 17 个完整 CF = 119B 预留
    assert bs == 17
    assert grant == 119
    assert 6 + grant <= 128  # 单路公平上限


def test_plan_second_window_uses_full_slice():
    remaining = 400
    bs, grant = isotp.plan_fc_window(
        remaining=remaining, available=130, self_used=0, quota_total=256
    )
    assert bs == 18
    assert grant == 126
    assert grant <= 128


def test_plan_final_short_frame():
    bs, grant = isotp.plan_fc_window(
        remaining=3, available=256, self_used=0, quota_total=256
    )
    assert (bs, grant) == (1, 3)


def test_plan_final_window_within_quota():
    # 剩 100B（15 个 CF，最后一个短帧），额度充足 -> 一窗收完
    bs, grant = isotp.plan_fc_window(
        remaining=100, available=256, self_used=0, quota_total=256
    )
    assert bs == 15
    assert grant == 100


def test_plan_two_channels_never_exceed_quota():
    # 模拟两路连续规划：A 先拿满公平窗，B 在剩余额度内规划
    a_bs, a_grant = isotp.plan_fc_window(
        remaining=600, available=256, self_used=6, quota_total=256
    )
    used_a = 6 + a_grant
    avail_b = 256 - used_a
    b_bs, b_grant = isotp.plan_fc_window(
        remaining=600, available=avail_b, self_used=6, quota_total=256
    )
    used_b = 6 + b_grant
    assert used_a + used_b <= 256
    assert a_bs >= 1 and b_bs >= 1


def test_envelope_header_constant():
    assert HEADER_LEN == 13
