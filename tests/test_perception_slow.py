"""慢线测试：Buff 三态防抖、UI 掩膜剔除、慢线线程与 LatestSlot 语义。

慢线线程只做"取最新帧 → 检测 → 覆盖写单槽"，其中检测在 M1 是占位实现，
因此线程测试用 Stub 检测器验证**调度与槽位语义**，不验证模型精度。
"""

from __future__ import annotations

import dataclasses
import time

import numpy as np
import pytest

from perception.calib.loader import Calib, load_calib
from perception.frame import to_bgra_view
from perception.slow.backend import NullBackend, create_backend
from perception.slow.buffs import (
    BuffTracker,
    STATE_ABSENT,
    STATE_MAYBE_ABSENT,
    STATE_MAYBE_PRESENT,
    STATE_PRESENT,
)
from perception.slow.detector import MobDetector, build_mob_detection, build_mob_entity
from perception.slow.ui_mask import box_cover_ratio, build_ui_mask, center_in_mask, filter_boxes
from perception.slow.worker import MAX_RATE_HZ, MIN_RATE_HZ, SlowLane
from perception.snapshot import MobView, Reason
from perception.synth import build_scene


@pytest.fixture(scope="module")
def calib() -> Calib:
    return load_calib()


# ---------------------------------------------------------------------- Buff 防抖


def test_buff_flicker_never_reports_absent(calib: Calib) -> None:
    tracker = BuffTracker(calib.thresholds, 1)
    now = 0.0
    for _ in range(2):  # 连续 2 帧 PRESENT 才算"有"
        tracker.update({0: True}, now)
        now += 1 / 15
    slot = tracker.update({0: True}, now)[0]
    assert slot.state == STATE_PRESENT

    # 闪烁：单帧空（远不到 300ms 时基）→ 只降级到 MAYBE_ABSENT，绝不报 ABSENT
    slot = tracker.update({0: False}, now + 0.05)[0]
    assert slot.state == STATE_MAYBE_ABSENT
    slot = tracker.update({0: True}, now + 0.10)[0]
    assert slot.state == STATE_PRESENT
    assert slot.absent_for_ms == 0.0


def test_buff_absent_needs_frames_and_time(calib: Calib) -> None:
    tracker = BuffTracker(calib.thresholds, 1)
    for step in range(2):
        tracker.update({0: True}, step / 15)
    slot = tracker.update({0: True}, 2 / 15)[0]
    assert slot.state == STATE_PRESENT

    # 3 帧全空但只过了 133ms：帧数满足、时基不满足 → 仍不许报 ABSENT
    slot = tracker.update({0: False}, 3 / 15)[0]
    slot = tracker.update({0: False}, 4 / 15)[0]
    slot = tracker.update({0: False}, 5 / 15)[0]
    assert slot.state == STATE_MAYBE_ABSENT
    assert slot.absent_for_ms == pytest.approx(133.3, abs=2.0)

    # 继续为空直到超过 300ms 时基（首次为空在 t=0.2s）→ ABSENT
    slot = tracker.update({0: False}, 0.55)[0]
    assert slot.state == STATE_ABSENT
    assert slot.absent_for_ms >= calib.thresholds.buff_absent_ms


def test_buff_recovery_needs_two_present_frames(calib: Calib) -> None:
    tracker = BuffTracker(calib.thresholds, 1)
    tracker.update({0: True}, 0.0)
    tracker.update({0: True}, 0.1)
    for t in (0.2, 0.5, 0.9):
        tracker.update({0: False}, t)
    slot = tracker.update({0: False}, 1.3)[0]
    assert slot.state == STATE_ABSENT

    slot = tracker.update({0: True}, 1.4)[0]
    assert slot.state == STATE_MAYBE_PRESENT  # 单帧误亮不算恢复
    slot = tracker.update({0: True}, 1.5)[0]
    assert slot.state == STATE_PRESENT


def test_buff_unreadable_keeps_state(calib: Calib) -> None:
    tracker = BuffTracker(calib.thresholds, 2)
    tracker.update({0: True, 1: True}, 0.0)
    tracker.update({0: True, 1: True}, 0.1)
    slots = tracker.update({0: True}, 0.2)  # 槽 1 本帧"看不清"
    assert slots[0].state == STATE_PRESENT
    assert slots[1].state == STATE_PRESENT and slots[1].conf is None


def test_buff_tracker_reset(calib: Calib) -> None:
    tracker = BuffTracker(calib.thresholds, 2)
    tracker.update({0: True}, 0.0)
    tracker.update({0: True}, 0.1)
    tracker.reset()
    slots = tracker.update({}, 0.2)
    assert all(slot.state == STATE_ABSENT for slot in slots)


# ---------------------------------------------------------------------- UI 掩膜


def test_ui_mask_and_box_filter(calib: Calib) -> None:
    mask = build_ui_mask(calib.ui_mask, 1280, 720)
    assert mask.shape == (720, 1280) and mask.dtype == np.uint8

    top_hud_box = (100.0, 10.0, 160.0, 50.0)  # 顶部 HUD 内 → 剔除
    assert center_in_mask(top_hud_box, mask)
    assert box_cover_ratio(top_hud_box, mask) == pytest.approx(1.0)
    assert filter_boxes([top_hud_box], mask, cover_max=calib.thresholds.ui_mask_cover) == ()

    middle_box = (500.0, 400.0, 560.0, 460.0)  # 画面中部 → 保留
    assert not center_in_mask(middle_box, mask)
    assert filter_boxes([middle_box], mask, cover_max=calib.thresholds.ui_mask_cover) == (middle_box,)


# ---------------------------------------------------------------------- 后端与检测器


def test_null_backend_reports_missing_model(calib: Calib, tmp_path) -> None:
    """权重缺失：``MISSING_MODEL`` + ``ready=False``，``infer`` 恒 ``None``（绝不返回空检测框）。"""
    cfg = dataclasses.replace(calib.model, path="models/__no_such_model__.onnx")
    backend = create_backend(cfg, root=tmp_path)
    assert isinstance(backend, NullBackend)
    assert backend.ready is False
    assert backend.reason is Reason.MISSING_MODEL
    assert backend.infer(np.zeros((1, 3, 8, 8), dtype=np.float32)) is None


def test_null_backend_keeps_explicit_reason() -> None:
    backend = NullBackend((640, 384), reason=Reason.DISABLED)
    assert backend.ready is False and backend.reason is Reason.DISABLED
    assert backend.infer(np.zeros((1, 3, 8, 8), dtype=np.float32)) is None


def test_create_backend_is_not_ready_without_runtime(calib: Calib) -> None:
    """权重存在但运行时/权重格式不可用：必须 ``ready=False`` 并说明原因，不许假装能跑。"""
    backend = create_backend(calib.model)
    assert backend.ready is False
    assert backend.reason in (Reason.BACKEND_ERROR, Reason.MISSING_MODEL)
    assert backend.infer(np.zeros((1, 3, 8, 8), dtype=np.float32)) is None


def test_mob_detector_without_backend_reports_reason(calib: Calib) -> None:
    detector = MobDetector(calib)
    frame = build_scene(calib, captured_at=1.0)
    view = to_bgra_view(frame)
    mob_view, reason = detector.detect(view, source_seq=1, captured_at=1.0, now=1.001)
    assert mob_view is None and reason in (Reason.BACKEND_ERROR, Reason.MISSING_MODEL)


def test_mob_entity_never_carries_world_coordinates() -> None:
    """感知侧的 MobEntity：x/y 必须为 None，平台归属留 -1（由 world_model 填）。"""
    entity = build_mob_entity(mob_id=3, cls="snail", conf=0.74, detected_at=12.5)
    assert entity.x is None and entity.y is None
    assert entity.platform_id == -1
    assert entity.detected_at == 12.5 and entity.conf == pytest.approx(0.74)


def test_mob_detection_carries_screen_bbox_and_anchor() -> None:
    """屏幕事实：bbox 为客户区像素，anchor_px 固定取脚点 (cx, y2)。"""
    detection = build_mob_detection(
        mob_id=3, cls="snail", conf=0.74, bbox=(612.0, 421.0, 658.0, 470.0), track_id=5
    )
    assert detection.bbox == (612.0, 421.0, 658.0, 470.0)
    assert detection.anchor_px == (pytest.approx(635.0), pytest.approx(470.0))
    assert detection.track_id == 5 and detection.platform_id == -1


def test_mob_detection_rejects_degenerate_bbox() -> None:
    with pytest.raises(ValueError, match="bbox"):
        build_mob_detection(mob_id=1, cls="snail", conf=0.5, bbox=(10.0, 20.0, 10.0, 30.0))


def test_mob_view_pairs_entities_with_detections() -> None:
    entity = build_mob_entity(mob_id=3, cls="snail", conf=0.74, detected_at=12.5)
    detection = build_mob_detection(mob_id=3, cls="snail", conf=0.74, bbox=(0.0, 0.0, 8.0, 10.0))
    view = MobView(
        mobs=(entity,),
        detections=(detection,),
        source_seq=9,
        source_captured_at=12.5,
        produced_at=12.52,
    )
    assert [mob.mob_id for mob in view.mobs] == [item.mob_id for item in view.detections]
    assert view.age_ms(12.55) == pytest.approx(50.0, abs=1.0)


# ---------------------------------------------------------------------- 慢线线程


class _StubDetector:
    """会真出结果的假检测器：只验证调度/槽位，不涉及模型。"""

    ready = True
    backend_name = "stub"

    def __init__(self) -> None:
        self.calls = 0

    def detect(self, view, *, source_seq, captured_at, now):
        self.calls += 1
        return (
            MobView(
                mobs=(),
                detections=(
                    build_mob_detection(mob_id=1, cls="snail", conf=0.8, bbox=(10.0, 20.0, 30.0, 40.0)),
                ),
                source_seq=source_seq,
                source_captured_at=captured_at,
                produced_at=now,
                backend="stub",
                input_size=(640, 352),
                infer_ms=0.5,
            ),
            None,
        )


def test_slow_lane_rate_is_clamped(calib: Calib) -> None:
    frame = build_scene(calib, captured_at=0.0)
    lane = SlowLane(calib, lambda: frame, rate_hz=99.0)
    assert lane.stats().rate_hz == MAX_RATE_HZ
    lane = SlowLane(calib, lambda: frame, rate_hz=1.0)
    assert lane.stats().rate_hz == MIN_RATE_HZ


def test_slow_lane_without_model_never_publishes(calib: Calib) -> None:
    frame = build_scene(calib, captured_at=0.0)
    lane = SlowLane(calib, lambda: frame, rate_hz=20.0)
    lane.start()
    try:
        deadline = time.monotonic() + 2.0
        while lane.stats().runs == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert lane.latest() is None
        # 权重在但运行时不可用 ⇒ BACKEND_ERROR；权重缺失 ⇒ MISSING_MODEL（都必须是"未产出"）
        assert lane.reason in (Reason.BACKEND_ERROR, Reason.MISSING_MODEL)
        buffs, buff_reason = lane.latest_buffs()
        # 默认标定里没有 buff 素材：连"这一格是空的"都判定不了 ⇒ NOT_CALIBRATED
        assert buffs is None and buff_reason is Reason.NOT_CALIBRATED
    finally:
        lane.stop(timeout=1.0)
    assert lane.stats().runs > 0


def test_slow_lane_publishes_latest_only(calib: Calib) -> None:
    counter = {"seq": 0}

    def getter():
        counter["seq"] += 1
        return build_scene(calib, captured_at=counter["seq"] * 0.01, content_seq=counter["seq"])

    stub = _StubDetector()
    lane = SlowLane(calib, getter, rate_hz=20.0, detector=stub)
    lane.start()
    try:
        deadline = time.monotonic() + 2.0
        while lane.latest() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        view = lane.latest()
        assert view is not None and view.backend == "stub"
        assert view.detections and view.detections[0].anchor_px == (pytest.approx(20.0), pytest.approx(40.0))
        first_seq = view.source_seq
        time.sleep(0.15)
        later = lane.latest()
        assert later is not None and later.source_seq >= first_seq  # 覆盖写，只保留最新
        assert lane.stats().published >= 1
    finally:
        lane.stop(timeout=1.0)
    assert stub.calls >= 1
