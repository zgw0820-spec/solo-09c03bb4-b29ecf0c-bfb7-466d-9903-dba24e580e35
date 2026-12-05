"""共享额度账本的记账不变量测试。"""
from app.quota import QuotaLedger


def test_reserve_and_transitions():
    led = QuotaLedger(256)
    assert led.reserve_grant("A", 119) is True
    assert led.used_total() == 119
    assert led.snapshot()["per_channel"]["A"] == {"pending": 0, "granted": 119, "used": 119}

    # 一个 CF 到达 7B：granted -> pending
    led.on_cf_payload("A", 7)
    q = led.sessions["A"]
    assert q.granted == 112 and q.pending == 7
    assert led.used_total() == 119  # 总额不变

    # 落盘 7B：pending 释放
    led.on_persisted("A", 7)
    assert q.pending == 0
    assert led.used_total() == 112


def test_ff_payload_counts_before_grant():
    led = QuotaLedger(256)
    led.on_ff_payload("A", 6)
    assert led.used_total() == 6
    assert led.sessions["A"].pending == 6


def test_oversubscription_rejected():
    led = QuotaLedger(256)
    assert led.reserve_grant("A", 130) is True  # 超过公平切片但总额允许
    assert led.reserve_grant("B", 127) is False  # 130+127 > 256
    assert led.used_total() == 130
    # 被拒绝的预留不应入账
    assert "B" not in led.sessions or led.sessions["B"].used == 0


def test_two_channels_share_256():
    led = QuotaLedger(256)
    assert led.reserve_grant("A", 126)
    led.on_ff_payload("B", 6)
    assert led.reserve_grant("B", 124)  # 126 + 6 + 124 = 256
    assert led.used_total() == 256
    assert led.remaining() == 0
    assert led.reserve_grant("A", 1) is False


def test_release_returns_all_quota():
    led = QuotaLedger(256)
    led.reserve_grant("A", 126)
    led.on_cf_payload("A", 70)
    led.on_ff_payload("B", 6)
    led.reserve_grant("B", 120)
    assert led.used_total() > 0
    led.release_session("A")
    assert led.sessions["A"].used == 0
    # B 的占用原样保留
    assert led.sessions["B"].used == 126
    led.release_session("B")
    assert led.used_total() == 0


def test_persisted_never_negative():
    led = QuotaLedger(256)
    led.on_persisted("A", 100)  # 从未收到
    assert led.sessions["A"].pending == 0
