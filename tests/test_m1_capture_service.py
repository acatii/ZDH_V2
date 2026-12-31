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


class _StepClock:
    """可控单调时钟：默认冻结，只有显式 ``advance()`` 才前进。

    测试侧消除时间敏感：帧年龄不再取决于"真实睡眠多久"与"采集线程是否恰好插进一帧"，
    而是由本对象精确决定，全量并发运行时也不会抖。
    """

    __slots__ = ("_now",)

    def __init__(self, start: float = 1000.0) -> None:
        self._now = float(start)

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("时钟只能前进")
        self._now += float(seconds)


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
    """``latest()`` 默认按精确动作门限校验：过期帧直接返回 None。

    确定性写法（原来用真实时钟 + ``sleep``，全量并行时偶发失败）：
    1. 注入可控时钟，帧的 ``captured_at`` 由它决定；
    2. **先停线程**再推进时钟——此时单槽不可能再被写入新帧，年龄完全可控；
    3. 用"恰好等于门限不算过期、超过门限必过期"验证边界语义。
    """
    clock = _StepClock()
    cfg = CaptureConfig()
    source = FakeFrameSource(cfg, clock=clock)
    service = CaptureService([("fake", source)], cfg, clock=clock)
    try:
        service.start()
        assert _wait_until(lambda: service.latest(max_age_ms=10_000) is not None)
        service.stop()  # 停线程后无新帧写入，年龄只由 clock 决定

        published = service.slot.get()
        assert published is not None
        assert service.latest(max_age_ms=10_000) is published

        # 前进 1.0ms：与门限相等不算过期（判据是 age > limit）
        clock.advance(0.001)
        assert service.latest(max_age_ms=1.0) is published

        # 再前进 0.5ms：age=1.5ms > 1.0ms，必须判过期
        clock.advance(0.0005)
        assert service.latest(max_age_ms=1.0) is None

        # 缺省门限取 cfg.max_frame_age_ms（200ms），同一帧仍然可用
        assert service.latest() is published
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
