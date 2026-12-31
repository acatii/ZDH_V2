"""M2：采集侧标定守卫（尺寸 / DPI 不符即拒绝硬跑）。

两条硬规则各自的失败表现（没有守卫时的真实后果）：
- 启动期不校验：感知层的 ROI 全部按标定尺寸摆放，画面尺寸一变就会指向错误区域，
  系统"看起来在动、其实全错"，且不会有任何报错；
- 运行期不锁存：以前 `RESOLUTION_CHANGED` 只在突变那一帧抬起，下一帧同尺寸就自动清除，
  于是 500ms 后就带着"未知标定"继续跑。现在必须锁存到人工重新标定为止。

用例覆盖：
1. 未声明标定 → 守卫完全不生效（向后兼容，避免影响只做整屏自检的场景）；
2. 启动尺寸不符 / DPI 不符 → 直接拒绝，并给出"请重新标定"的可执行提示；
3. 启动相符 → 正常放行；
4. `CaptureService.start()` 被拒后会关掉刚打开的后端（不留半开状态）；
5. 运行中突变 → `RESOLUTION_CHANGED`（L1）且**锁存**：画面稳定也不许自动回 L0；
6. 人工 `recalibrate()` 是唯一解锁路径；
7. 配置层拒绝"只给宽不给高"的半个标定。
"""

from __future__ import annotations

import pytest

from capture.backends.fake import FakeFrameSource, FakeOp, step
from capture.calibration import CalibrationMismatch, ExpectedGeometry
from capture.config import CaptureConfig
from capture.frame import (
    GrabResult,
    ProbeResult,
    RawFrame,
    SourceHealth,
    SourceState,
)
from capture.safety import ActionKind, SafetyLevel, SafetyStateMachine, Trigger
from capture.supervisor import CaptureCore, CaptureService


class Clock:
    """可手动推进的单调时钟（秒）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, ms: float) -> None:
        self.t += ms / 1000.0


class StubSource:
    """固定几何的桩后端：只用于验证启动期守卫与"拒绝后关后端"。"""

    backend = "stub"
    priority = 10

    def __init__(self, width: int, height: int, dpi_scale: float = 1.0) -> None:
        self.width = width
        self.height = height
        self.dpi_scale = dpi_scale
        self.open_calls = 0
        self.close_calls = 0

    def probe(self, cfg: object | None = None) -> ProbeResult:
        return ProbeResult.ok(backend=self.backend)

    def open(self, cfg: object | None = None) -> None:
        self.open_calls += 1

    def grab(self, deadline_ms: int = 16) -> GrabResult:
        return GrabResult.new_frame(
            RawFrame(
                width=self.width,
                height=self.height,
                captured_at=0.0,
                window_focused=True,
                client_rect=(0, 0, self.width, self.height),
                dpi_scale=self.dpi_scale,
                surface=None,
            )
        )

    def close(self) -> None:
        self.close_calls += 1

    @property
    def health(self) -> SourceHealth:
        return SourceHealth(backend=self.backend, state=SourceState.OK)


def _calibrated_cfg(width: int = 160, height: int = 90, dpi: float = 0.0) -> CaptureConfig:
    return CaptureConfig(
        expected_client_width=width,
        expected_client_height=height,
        expected_dpi_scale=dpi,
    )


def _core(cfg: CaptureConfig, source: object, clock: Clock) -> CaptureCore:
    core = CaptureCore([(getattr(source, "backend", "stub"), source)], cfg, clock=clock)  # type: ignore[arg-type]
    core.open_current()
    return core


# ---------------------------------------------------------------------------- 配置层


def test_config_rejects_half_declared_calibration() -> None:
    """只给宽不给高等于"不知道标定几何"，必须在配置期拒绝而不是运行期猜。"""
    with pytest.raises(ValueError, match="必须同时给出或同时留空"):
        CaptureConfig(expected_client_width=1280)
    with pytest.raises(ValueError, match="不得为负"):
        CaptureConfig(expected_client_width=-1, expected_client_height=-1)


def test_expected_geometry_describe_and_declared() -> None:
    assert ExpectedGeometry().declared is False
    assert ExpectedGeometry().describe() == "未声明标定"
    assert ExpectedGeometry(width=160, height=90, dpi_scale=1.5).describe() == "160x90@1.5x"
    assert ExpectedGeometry(width=160, height=90).describe() == "160x90@任意DPI"


def test_expected_geometry_rejects_partial_size() -> None:
    with pytest.raises(ValueError, match="必须同时给宽高"):
        ExpectedGeometry(width=160)


# ---------------------------------------------------------------------------- 启动期


def test_undeclared_calibration_skips_guard() -> None:
    """未声明标定：启动校验直接放行（整屏自检等场景不该被这条守卫挡住）。"""
    clock = Clock()
    cfg = CaptureConfig()
    core = _core(cfg, StubSource(800, 600), clock)
    assert core.verify_calibration() is None
    assert core.calibration_mismatch is None


def test_startup_size_mismatch_is_rejected_with_recalibrate_hint() -> None:
    """启动尺寸不符：抛异常并给出"请重新标定"的提示，而不是带病开跑。"""
    clock = Clock()
    core = _core(_calibrated_cfg(1280, 720), StubSource(800, 600), clock)

    with pytest.raises(CalibrationMismatch) as excinfo:
        core.verify_calibration()

    message = str(excinfo.value)
    assert "重新标定" in message
    assert "1280x720" in message and "800x600" in message
    assert excinfo.value.field == "size"
    assert core.calibration_mismatch is not None


def test_startup_dpi_mismatch_is_rejected() -> None:
    """尺寸一致但 DPI 缩放不符：同样拒绝（ROI 坐标在缩放后也会错位）。"""
    clock = Clock()
    core = _core(_calibrated_cfg(1280, 720, dpi=1.5), StubSource(1280, 720, dpi_scale=1.0), clock)

    with pytest.raises(CalibrationMismatch) as excinfo:
        core.verify_calibration()
    assert excinfo.value.field == "dpi"


def test_startup_dpi_within_tolerance_passes() -> None:
    """容差内的 DPI 抖动不算不符（不同后端路径可能上报 1.0 / 1.0001）。"""
    clock = Clock()
    core = _core(_calibrated_cfg(1280, 720, dpi=1.0), StubSource(1280, 720, dpi_scale=1.004), clock)
    assert core.verify_calibration() is None


def test_service_start_rejects_and_closes_backend() -> None:
    """被拒绝后必须把刚打开的后端关掉，不留半开状态。"""
    clock = Clock()
    source = StubSource(800, 600)
    service = CaptureService([("stub", source)], _calibrated_cfg(1280, 720), clock=clock)

    with pytest.raises(CalibrationMismatch):
        service.start()

    assert service.running is False
    assert source.close_calls >= 1


def test_service_start_passes_when_calibration_matches() -> None:
    clock = Clock()
    source = StubSource(1280, 720)
    service = CaptureService([("stub", source)], _calibrated_cfg(1280, 720), clock=clock)
    try:
        service.start()
        assert service.running is True
        assert service.calibration_mismatch is None
    finally:
        service.stop()


# ---------------------------------------------------------------------------- 运行期


def _resize_core(clock: Clock, cfg: CaptureConfig) -> tuple[CaptureCore, FakeFrameSource]:
    """先出 160x90 正常帧，再出 320x180（模拟玩家改分辨率/换屏）。"""
    source = FakeFrameSource(
        cfg,
        script=(
            step(FakeOp.NEW_FRAME, times=1),  # 第一帧：与标定一致（160x90）
            step(FakeOp.RESIZE, times=1, width=320, height=180),  # 第二帧：突变
            step(FakeOp.NEW_FRAME, times=999),
        ),
        width=160,
        height=90,
        clock=clock,
    )
    core = CaptureCore([("fake", source)], cfg, clock=clock)
    core.open_current()
    return core, source


def test_runtime_resize_is_latched_until_recalibrate() -> None:
    """运行中突变：抬 `RESOLUTION_CHANGED` 后**不许**因为画面稳定就自动清除。"""
    clock = Clock()
    core, source = _resize_core(clock, _calibrated_cfg(160, 90))

    core.feed(source.grab(), clock())
    assert Trigger.RESOLUTION_CHANGED not in core.triggers

    core.feed(source.grab(), clock())  # 变到 320x180
    assert Trigger.RESOLUTION_CHANGED in core.triggers
    assert core.calibration_mismatch is not None

    clock.advance(16)
    for _ in range(5):  # 画面已经"稳定"在同尺寸，但仍然不是标定尺寸
        core.feed(source.grab(), clock())
        core.tick(clock())
        clock.advance(16)
    assert Trigger.RESOLUTION_CHANGED in core.triggers
    assert core.snapshot(_safety_snapshot(core, clock), clock()).calibration_ok is False


def test_runtime_mismatch_raises_l1_with_release_all_first() -> None:
    """标定不符必须落 L1，且首个安全动作必为 `RELEASE_ALL`（先松手再改状态）。"""
    clock = Clock()
    cfg = _calibrated_cfg(160, 90)
    safety = SafetyStateMachine(cfg.safety)
    core, source = _resize_core(clock, cfg)

    core.feed(source.grab(), clock())
    core.feed(source.grab(), clock())

    actions = safety.apply(core.triggers, clock())
    assert safety.level is SafetyLevel.L1
    assert actions[0].kind is ActionKind.RELEASE_ALL


def test_unknown_calibration_never_auto_recovers() -> None:
    """只要画面没回到标定几何，稳定窗口过后也只能停在 L1。"""
    clock = Clock()
    cfg = _calibrated_cfg(160, 90)
    safety = SafetyStateMachine(cfg.safety)
    core, source = _resize_core(clock, cfg)

    core.feed(source.grab(), clock())
    core.feed(source.grab(), clock())
    safety.apply(core.triggers, clock())
    assert safety.level is SafetyLevel.L1

    for _ in range(30):  # 累计 1.2s，远超 stable_recover_ms(500ms)
        clock.advance(40)
        core.feed(source.grab(), clock())
        core.tick(clock())
        safety.apply(core.triggers, clock())
    assert safety.level is SafetyLevel.L1


def test_recalibrate_is_the_only_unlock_path() -> None:
    """人工重新标定后：不一致标记清除、触发源解除，稳定窗口过后回到 L0。"""
    clock = Clock()
    cfg = _calibrated_cfg(160, 90)
    safety = SafetyStateMachine(cfg.safety)
    core, source = _resize_core(clock, cfg)

    core.feed(source.grab(), clock())
    core.feed(source.grab(), clock())
    safety.apply(core.triggers, clock())
    assert safety.level is SafetyLevel.L1

    core.recalibrate(320, 180, 1.0)
    assert core.calibration_mismatch is None
    assert Trigger.RESOLUTION_CHANGED not in core.triggers

    clock.advance(16)
    core.feed(source.grab(), clock())
    core.tick(clock())
    safety.apply(core.triggers, clock())
    clock.advance(cfg.safety.stable_recover_ms + 50)
    safety.apply(core.triggers, clock())
    assert safety.level is SafetyLevel.L0


def _safety_snapshot(core: CaptureCore, clock: Clock):
    """便捷：拿一份与 core 触发源无关的只读安全快照（仅用于读 `calibration_ok`）。"""
    return SafetyStateMachine().snapshot()
