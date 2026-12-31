"""M1 采集监督器（纯逻辑）单元测试：无新帧复用、判据、重建、降级、回切。

时钟由测试注入，因此不需要 sleep；后端用 FakeFrameSource 或本文件的极简桩实现。
"""

from __future__ import annotations

import pytest

from capture.backends.fake import FakeFrameSource, step, FakeOp
from capture.config import CaptureConfig
from capture.frame import (
    CaptureOpenError,
    FrameSource,
    GrabResult,
    ProbeResult,
    RawFrame,
    SourceHealth,
    SourceState,
    GrabStatus,
)
from capture.safety import SafetyStateMachine, Trigger
from capture.supervisor import CaptureCore


class Clock:
    """可手动推进的单调时钟（秒）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, ms: float) -> None:
        self.t += ms / 1000.0


class FlakySource:
    """可控失败的后端桩：open 成功 N 次之后开始失败。"""

    backend = "flaky"
    priority = 50

    def __init__(self, cfg: CaptureConfig, *, open_ok_times: int = 1, grab_result: GrabResult | None = None) -> None:
        self._open_ok_times = open_ok_times
        self.open_calls = 0
        self.close_calls = 0
        self._grab_result = grab_result or GrabResult.failed("stub: 永不成功")

    def probe(self, cfg: object | None = None) -> ProbeResult:
        return ProbeResult.ok(backend=self.backend)

    def open(self, cfg: object | None = None) -> None:
        self.open_calls += 1
        if self.open_calls > self._open_ok_times:
            raise CaptureOpenError("flaky: 注入 open 失败")

    def grab(self, deadline_ms: int = 16) -> GrabResult:
        return self._grab_result

    def close(self) -> None:
        self.close_calls += 1

    @property
    def health(self) -> SourceHealth:
        return SourceHealth(backend=self.backend, state=SourceState.OK)


def _core(chain, cfg: CaptureConfig, clock: Clock, start_index: int = 0) -> CaptureCore:
    core = CaptureCore(chain, cfg, clock=clock, start_index=start_index)
    core.open_current()
    return core


# ---------------------------------------------------------------------------- 无新帧语义


def test_wait_timeout_reuses_previous_frame_without_advancing_content_seq() -> None:
    """``WAIT_TIMEOUT`` = 桌面无变化：复用上一帧，captured_at 不变，content_seq 不递增。"""
    cfg = CaptureConfig()
    clock = Clock()
    source = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake", source)], cfg, clock)

    first = core.feed(source.grab(), clock())
    assert first is not None
    assert first.stale is False
    assert first.content_seq == 1

    clock.advance(16)
    second = core.feed(GrabResult.no_new_frame(), clock())
    assert second is not None
    assert second.stale is True
    assert second.content_seq == first.content_seq  # 内容序号不前进
    assert second.packet.captured_at == first.packet.captured_at  # 内容时刻不变
    assert second.packet.frame_seq == first.packet.frame_seq + 1  # 发布序号仍前进
    assert second.generation == first.generation

    # 无新帧不是失败：不应触发任何安全触发源
    core.tick(clock())
    assert core.triggers == ()


def test_stale_reuse_can_be_disabled() -> None:
    cfg = CaptureConfig(allow_stale_reuse=False)
    clock = Clock()
    source = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake", source)], cfg, clock)
    core.feed(source.grab(), clock())
    clock.advance(16)
    assert core.feed(GrabResult.no_new_frame(), clock()) is None
    snap = core.snapshot(SafetyStateMachine().snapshot(), clock())
    assert snap.consecutive_failures == 1


# ---------------------------------------------------------------------------- 黑屏 / 失焦


def test_consecutive_black_frames_raise_black_trigger() -> None:
    cfg = CaptureConfig(black_consecutive=3)
    clock = Clock()
    source = FakeFrameSource(cfg, clock=clock, script=(step(FakeOp.BLACK, times=5),))
    core = _core([("fake", source)], cfg, clock)

    core.tick(clock())
    assert Trigger.BLACK_SCREEN not in core.triggers
    for _ in range(3):
        clock.advance(16)
        frame = core.feed(source.grab(), clock())
        assert frame is not None and frame.black_suspect is True
        core.tick(clock())
    assert Trigger.BLACK_SCREEN in core.triggers

    # 画面恢复后触发源应撤销
    core.feed(GrabResult.new_frame(_raw(clock)), clock())
    core.tick(clock())
    assert Trigger.BLACK_SCREEN not in core.triggers


def test_focus_lost_trigger_requires_configured_window() -> None:
    cfg = CaptureConfig(window_title_keyword="MapleStory")
    clock = Clock()
    source = FakeFrameSource(
        cfg,
        clock=clock,
        script=(step(FakeOp.FOCUS_LOST, times=1), step(FakeOp.FOCUS_BACK, times=1)),
    )
    core = _core([("fake", source)], cfg, clock)
    frame = core.feed(source.grab(), clock())
    assert frame is not None and frame.packet.window_focused is False
    core.tick(clock())
    assert Trigger.FOCUS_LOST in core.triggers

    clock.advance(16)
    core.feed(source.grab(), clock())
    core.tick(clock())
    assert Trigger.FOCUS_LOST not in core.triggers


# ---------------------------------------------------------------------------- 帧年龄双阈值


def test_frame_age_uses_pause_threshold_of_current_backend() -> None:
    cfg = CaptureConfig(pause_frame_age_ms=200.0, degraded_pause_frame_age_ms=400.0)
    clock = Clock()
    primary = FakeFrameSource(cfg, clock=clock)
    fallback = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake", primary), ("fake2", fallback)], cfg, clock)

    core.feed(primary.grab(), clock())
    clock.advance(300)
    core.tick(clock())
    assert Trigger.FRAME_TOO_OLD in core.triggers  # 主后端 200ms 即过旧

    # 降级后端放宽到 400ms：同样的 300ms 不算过旧
    core2 = _core([("fake", primary), ("fake2", fallback)], cfg, clock, start_index=1)
    core2.feed(fallback.grab(), clock())
    clock.advance(300)
    core2.tick(clock())
    assert Trigger.FRAME_TOO_OLD not in core2.triggers
    clock.advance(150)
    core2.tick(clock())
    assert Trigger.FRAME_TOO_OLD in core2.triggers


# ---------------------------------------------------------------------------- 帧率判据 / 降级


def test_low_fps_degrades_to_next_backend() -> None:
    """2s 窗口实测 fps < 15 → 继续降级（而不是直接锁 L1）。"""
    cfg = CaptureConfig(fps_window_s=2.0, min_fps=15.0)
    clock = Clock()
    first = FakeFrameSource(cfg, clock=clock)
    second = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake-a", first), ("fake-b", second)], cfg, clock)

    for _ in range(22):  # 每 100ms 一帧 → 约 10fps
        core.feed(first.grab(), clock())
        core.tick(clock())
        clock.advance(100)

    assert core.backend == "fake-b"
    assert Trigger.FPS_LOW not in core.triggers


def test_low_fps_on_last_backend_raises_trigger() -> None:
    cfg = CaptureConfig(fps_window_s=2.0, min_fps=15.0)
    clock = Clock()
    only = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake-only", only)], cfg, clock)

    for _ in range(22):
        core.feed(only.grab(), clock())
        core.tick(clock())
        clock.advance(100)

    assert core.backend == "fake-only"
    assert Trigger.FPS_LOW in core.triggers


# ---------------------------------------------------------------------------- 重建 / 降级


def test_access_lost_triggers_rebuild_and_bumps_generation() -> None:
    cfg = CaptureConfig()
    clock = Clock()
    source = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake", source)], cfg, clock)
    core.feed(source.grab(), clock())
    assert core.generation == 0

    result = core.feed(GrabResult.lost("dxgi: ACCESS_LOST", hresult=0x887A002A), clock())
    assert result is None
    assert core.generation == 1
    assert core.last_frame is None  # 重建后旧帧作废，避免新旧坐标混用


def test_rebuild_failure_degrades_after_max_attempts() -> None:
    cfg = CaptureConfig(rebuild_max_attempts=3)
    clock = Clock()
    flaky = FlakySource(cfg, open_ok_times=1)
    backup = FakeFrameSource(cfg, clock=clock)
    core = _core([("flaky", flaky), ("fake", backup)], cfg, clock)

    for _ in range(3):
        core.feed(GrabResult.lost("boom"), clock())
    assert core.backend == "fake"
    assert flaky.close_calls >= 1


def test_all_backends_dead_raises_source_lost() -> None:
    cfg = CaptureConfig(rebuild_max_attempts=2)
    clock = Clock()
    flaky = FlakySource(cfg, open_ok_times=1)
    core = _core([("flaky", flaky)], cfg, clock)
    for _ in range(4):
        core.feed(GrabResult.lost("boom"), clock())
    assert Trigger.SOURCE_LOST in core.triggers


def test_geometry_change_forces_rebuild_and_raises_trigger() -> None:
    """分辨率 / DPI 突变：坐标映射失效 → 必须重建，并抬 RESOLUTION_CHANGED。"""
    cfg = CaptureConfig()
    clock = Clock()
    source = FakeFrameSource(cfg, clock=clock, script=(
        step(FakeOp.NEW_FRAME),
        step(FakeOp.RESIZE, width=200, height=120),
    ))
    core = _core([("fake", source)], cfg, clock)
    core.feed(source.grab(), clock())  # 160x90
    assert core.generation == 0

    clock.advance(16)
    core.feed(source.grab(), clock())  # 200x120 → 突变
    assert core.generation == 1
    assert Trigger.RESOLUTION_CHANGED in core.triggers


def test_dpi_change_is_treated_as_geometry_change() -> None:
    cfg = CaptureConfig()
    clock = Clock()
    source = FakeFrameSource(cfg, clock=clock, script=(step(FakeOp.NEW_FRAME), step(FakeOp.DPI_CHANGE, dpi=1.5)))
    core = _core([("fake", source)], cfg, clock)
    core.feed(source.grab(), clock())
    clock.advance(16)
    core.feed(source.grab(), clock())
    assert core.generation == 1
    assert Trigger.RESOLUTION_CHANGED in core.triggers


# ---------------------------------------------------------------------------- 回切


def test_upgrade_requires_dwell_and_confirmation() -> None:
    cfg = CaptureConfig(
        upgrade_probe_interval_s=10.0,
        upgrade_confirm_count=3,
        min_dwell_s=10.0,
    )
    clock = Clock()
    primary = FakeFrameSource(cfg, clock=clock)
    fallback = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake-a", primary), ("fake-b", fallback)], cfg, clock, start_index=1)
    assert core.backend == "fake-b"

    core.tick(clock())  # 未满最短停留时间
    assert core.backend == "fake-b"

    for expected in (1, 2, 3):
        clock.advance(10_000)
        core.tick(clock())
        if expected < 3:
            assert core.backend == "fake-b"
    assert core.backend == "fake-a"


# ---------------------------------------------------------------------------- 快照


def test_snapshot_reports_state_and_triggers() -> None:
    from capture.safety import SafetyStateMachine

    cfg = CaptureConfig()
    clock = Clock()
    source = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake", source)], cfg, clock)
    core.feed(source.grab(), clock())
    safety = SafetyStateMachine(cfg.safety)
    snap = core.snapshot(safety.snapshot(), clock())
    assert snap.backend == "fake"
    assert snap.state is SourceState.OK
    assert snap.stale is False
    assert snap.frame_age_ms == pytest.approx(0.0, abs=1.0)
    assert snap.paused is False


def _raw(clock: Clock, width: int = 160, height: int = 90) -> RawFrame:
    return RawFrame(
        width=width,
        height=height,
        captured_at=clock(),
        window_focused=True,
        client_rect=(0, 0, width, height),
        surface=None,
    )
