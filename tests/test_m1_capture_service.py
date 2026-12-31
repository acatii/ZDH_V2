"""M1 采集服务（线程壳 + 单槽 + 安全联动）测试：用假源跑真实线程。

这些用例会起线程但不需要窗口/GPU，全部在 1~2 秒内结束。
"""

from __future__ import annotations

import time

from core.slots import LatestSlot

from capture.backends.fake import FakeFrameSource, FakeOp, step
from capture.config import CaptureConfig
from capture.safety import ActionKind, SafetyLevel
from capture.supervisor import CaptureService


def _wait_until(predicate, timeout_s: float = 3.0, interval_s: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return predicate()


def _service(cfg: CaptureConfig | None = None, **fake_kwargs) -> tuple[CaptureService, FakeFrameSource]:
    cfg = cfg or CaptureConfig()
    source = FakeFrameSource(cfg, **fake_kwargs)
    service = CaptureService([("fake", source)], cfg)
    return service, source


def test_service_publishes_frames_into_latest_slot() -> None:
    service, _ = _service()
    try:
        service.start()
        assert _wait_until(lambda: service.slot.get() is not None)
        assert isinstance(service.slot, LatestSlot)  # 复用 core.slots，没有第二套队列
        frame = service.slot.get()
        assert frame is not None
        assert frame.packet.source_name == "fake"
        assert frame.stale is False
        assert _wait_until(lambda: (service.slot.get().packet.frame_seq) >= 3)
    finally:
        service.stop()


def test_latest_applies_precise_action_age_gate() -> None:
    """``latest()`` 默认按精确动作门限校验：过期帧直接返回 None。"""
    service, _ = _service()
    try:
        service.start()
        assert _wait_until(lambda: service.latest(max_age_ms=10_000) is not None)
        time.sleep(0.05)
        assert service.latest(max_age_ms=1.0) is None
    finally:
        service.stop()


def test_stop_is_idempotent_and_emits_release_all() -> None:
    service, _ = _service()
    service.start()
    assert _wait_until(lambda: service.slot.get() is not None)
    service.stop()
    service.stop()
    assert service.running is False
    actions = service.drain_actions()
    releases = [a for a in actions if a.kind is ActionKind.RELEASE_ALL]
    assert releases, "停止时必须产出 RELEASE_ALL（先全松键）"
    assert releases[-1].reason == "capture_stop"


def test_drain_actions_clears_queue() -> None:
    service, _ = _service()
    try:
        service.start()
        assert _wait_until(lambda: service.slot.get() is not None)
        service.drain_actions()
        assert service.drain_actions() == ()
    finally:
        service.stop()


def test_focus_lost_raises_l1_with_release_first() -> None:
    """失焦 → L1 软暂停；动作序列首个必须是 RELEASE_ALL，且绝不请求抢焦点。"""
    cfg = CaptureConfig(window_title_keyword="MapleStory")
    service, _ = _service(cfg, script=(step(FakeOp.FOCUS_LOST, times=999),))
    try:
        service.start()
        assert _wait_until(lambda: service.safety.level is SafetyLevel.L1)
        actions = service.drain_actions()
        kinds = [a.kind for a in actions]
        assert kinds[0] is ActionKind.RELEASE_ALL
        assert ActionKind.REQUEST_REFOCUS not in kinds
        snap = service.snapshot()
        assert snap.paused is True
        assert snap.safety.level is SafetyLevel.L1
    finally:
        service.stop()


def test_black_frames_raise_trigger_and_l1() -> None:
    cfg = CaptureConfig(black_consecutive=2)
    service, _ = _service(cfg, script=(step(FakeOp.BLACK, times=999),))
    try:
        service.start()
        assert _wait_until(lambda: service.snapshot().black_streak >= 2)
        assert _wait_until(lambda: service.safety.level is not SafetyLevel.L0)
    finally:
        service.stop()


def test_service_survives_plugin_exception() -> None:
    """插件违规抛异常时采集线程不能死：线程仍活、指标仍在推进。"""
    service, _ = _service(script=(step(FakeOp.RAISE), step(FakeOp.NEW_FRAME, times=999)))
    try:
        service.start()
        assert _wait_until(lambda: service.slot.get() is not None)
        assert service.running is True
    finally:
        service.stop()
