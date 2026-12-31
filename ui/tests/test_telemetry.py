"""遥测共享内存自检：只读消费、seqlock 丢半截帧、10Hz 合并、订阅计数归零。"""

from __future__ import annotations

import mmap
import struct
import uuid

import pytest

from ui.protocol.snapshot_codec import MobMark, Rect, WorldSnapshotSummary
from ui.protocol.telemetry import (
    DEFAULT_LAYOUT,
    SubscriberCounter,
    TelemetryError,
    TelemetryLayout,
    TelemetryMerger,
    TelemetryPublisher,
    TelemetryReader,
    TelemetrySession,
    TelemetryUnavailable,
    encode_payload,
)

_SLOT_SEQ = struct.Struct("<Q")


def _name(tag: str) -> str:
    """每个用例一块独立共享内存，避免用例间串味。"""
    return f"zdh_selftest_{tag}_{uuid.uuid4().hex[:8]}"


def _frame(seq: int, *, x: float = 100.0, mob_x: float | None = 320.0) -> WorldSnapshotSummary:
    return WorldSnapshotSummary(
        snapshot_seq=seq,
        captured_at=1.0 + seq / 60.0,
        map_id="map_0",
        window_focused=True,
        user_yielded=False,
        world_x=x,
        world_y=540.0,
        vx=10.0,
        vy=0.0,
        cam_x=x - 640.0,
        cam_y=0.0,
        platform_id=1,
        loc_source="fused",
        confidence=0.9,
        mobs=(MobMark(7, mob_x, 520.0, 1, "snail", 0.8, 1.0),),
        view_rect=Rect(0.0, 0.0, 1280.0, 720.0),
    )


# --------------------------------------------------------------------------------------
# 基本读写闭环
# --------------------------------------------------------------------------------------


def test_publish_then_read_latest_roundtrip() -> None:
    name = _name("roundtrip")
    with TelemetryPublisher(name) as publisher, TelemetryReader(name) as reader:
        assert reader.read_latest() is None, "未发布时应返回 None 而不是抛异常"
        assert reader.last_error is not None

        publisher.publish(_frame(1))
        publisher.publish(_frame(2))
        latest = reader.read_latest()
        assert latest is not None and latest.snapshot_seq == 2
        assert latest.mobs[0].x == pytest.approx(320.0)
        assert reader.last_error is None
        assert reader.stats.stable_frames == 1


def test_reader_rejects_missing_or_mismatched_magic() -> None:
    name = _name("nomagic")
    # 读者自己先建映射时 magic 为空，必须明确报告“引擎没启动”，而不是读到垃圾
    with pytest.raises(TelemetryUnavailable, match="未初始化"):
        TelemetryReader(name)


def test_layout_mismatch_is_refused_not_guessed() -> None:
    name = _name("layout")
    with TelemetryPublisher(name):
        other = TelemetryLayout(slot_count=4, payload_capacity=DEFAULT_LAYOUT.payload_capacity)
        with pytest.raises(TelemetryUnavailable, match="槽几何"):
            TelemetryReader(name, other)


def test_reader_mapping_is_physically_read_only() -> None:
    name = _name("readonly")
    with TelemetryPublisher(name) as publisher, TelemetryReader(name) as reader:
        publisher.publish(_frame(1))
        with pytest.raises(TypeError):
            reader._buf[0:1] = b"x"  # type: ignore[index]  # 白盒断言：只读映射写不进去


# --------------------------------------------------------------------------------------
# seqlock：半截帧必须丢弃
# --------------------------------------------------------------------------------------


def test_torn_slot_is_skipped_and_previous_stable_frame_is_returned() -> None:
    name = _name("torn")
    with TelemetryPublisher(name) as publisher, TelemetryReader(name) as reader:
        publisher.publish(_frame(1))
        publisher.publish(_frame(2))
        assert reader.read_latest().snapshot_seq == 2  # type: ignore[union-attr]

        # 把最新槽的 seq 改成奇数，模拟“写端正在写”：读者必须退回上一稳定帧
        with mmap.mmap(-1, DEFAULT_LAYOUT.total_size, tagname=name) as raw:
            newest_index = 0
            newest_seq = 0
            for index in range(DEFAULT_LAYOUT.slot_count):
                seq = _SLOT_SEQ.unpack_from(raw, DEFAULT_LAYOUT.slot_offset(index))[0]
                if seq > newest_seq:
                    newest_seq, newest_index = seq, index
            _SLOT_SEQ.pack_into(raw, DEFAULT_LAYOUT.slot_offset(newest_index), newest_seq - 1)

        fallback = reader.read_latest()
        assert fallback is not None, "丢掉一帧后仍应拿到上一稳定帧"
        assert fallback.snapshot_seq == 1
        assert reader.stats.torn_slots >= 1


def test_decode_error_does_not_raise_and_is_reported() -> None:
    name = _name("badpayload")
    with TelemetryPublisher(name) as publisher, TelemetryReader(name) as reader:
        publisher.publish(_frame(1))
        # 直接在负载区写非法 JSON（模拟版本不匹配/坏包）
        with mmap.mmap(-1, DEFAULT_LAYOUT.total_size, tagname=name) as raw:
            base = DEFAULT_LAYOUT.slot_offset(1) + 8  # 第一帧落在 slot 1
            raw[base : base + 4] = b"{bad"
        assert reader.read_latest() is None
        assert reader.last_error is not None
        assert reader.stats.decode_errors == 1


def test_payload_over_capacity_is_rejected() -> None:
    with pytest.raises(TelemetryError, match="超过槽容量"):
        encode_payload(_frame(1), capacity=64)


# --------------------------------------------------------------------------------------
# 10Hz 合并
# --------------------------------------------------------------------------------------


def test_merger_throttles_to_ten_hertz_and_never_repeats_same_frame() -> None:
    name = _name("merge")
    with TelemetryPublisher(name) as publisher, TelemetryReader(name) as reader:
        merger = TelemetryMerger()
        publisher.publish(_frame(1))
        assert merger.poll(reader, 0.0).snapshot_seq == 1  # type: ignore[union-attr]
        assert merger.poll(reader, 0.05) is None, "同一帧不得重复产出"

        publisher.publish(_frame(2))
        assert merger.poll(reader, 0.05) is None, "未到 10Hz 节拍必须丢中间帧"
        assert merger.dropped == 1
        emitted = merger.poll(reader, 0.11)
        assert emitted is not None and emitted.snapshot_seq == 2

        merger.reset()
        assert merger.poll(reader, 0.12).snapshot_seq == 2  # type: ignore[union-attr]


# --------------------------------------------------------------------------------------
# 订阅计数与零开销
# --------------------------------------------------------------------------------------


def test_subscriber_counter_is_idempotent_and_can_close_safely() -> None:
    name = _name("subs")
    with TelemetryPublisher(name):
        counter = SubscriberCounter(name)
        assert counter.count == 0
        assert counter.acquire() == 1
        assert counter.acquire() == 1, "同一实例重复订阅不应累加"
        assert counter.release() == 0
        assert counter.release() == 0, "重复释放不得把计数挤到负数"
        counter.close()
        counter.close()
        with pytest.raises(TelemetryUnavailable, match="已关闭"):
            counter.count


def test_session_open_close_returns_to_zero_subscribers() -> None:
    name = _name("session")
    with TelemetryPublisher(name) as publisher:
        session = TelemetrySession(name)
        session.open()
        assert session.opened is True
        publisher.publish(_frame(1))
        first = session.poll(0.0)
        assert first is not None and first.snapshot_seq == 1

        with TelemetryReader(name) as probe:
            assert probe.subscriber_count() == 1

        session.close()
        assert session.opened is False
        with TelemetryReader(name) as probe:
            assert probe.subscriber_count() == 0, "关闭 Overlay 后引擎侧必须回到零订阅"
        assert session.poll(0.5) is None, "关闭后不得再读"
        session.close()  # 幂等


def test_session_open_failure_rolls_back_subscription() -> None:
    name = _name("rollback")
    with pytest.raises(TelemetryUnavailable):
        TelemetrySession(name).open()
    with TelemetryPublisher(name) as publisher:
        with TelemetryReader(name) as probe:
            assert probe.subscriber_count() == 0


def test_reader_close_is_idempotent_and_stops_reads() -> None:
    name = _name("closeread")
    with TelemetryPublisher(name) as publisher:
        reader = TelemetryReader(name)
        publisher.publish(_frame(1))
        assert reader.read_latest() is not None
        reader.close()
        reader.close()
        assert reader.closed is True
        assert reader.read_latest() is None
