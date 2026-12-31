"""假帧源：无窗口、无 GPU、无原生库也能跑完整采集链单测。

能力（对应 M1-3 / M1-7 / M1-9 的测试诉求）：
- 注入**黑屏**（真像素全黑，让监督器走真实亮度判据，而不是被喂一个布尔值）；
- 注入**失焦 / 恢复**；
- 注入**掉帧**（``NO_NEW_FRAME``：模拟 ``DXGI_ERROR_WAIT_TIMEOUT``，桌面无变化）；
- 注入**分辨率 / DPI 突变**；
- 注入**失败与链路丢失**（``FAILED`` / ``LOST``），验证重建与降级；
- 注入**目标消失**（``WINDOW_GONE`` / ``PROCESS_GONE``），验证"窗口被销毁 / 进程退出"
  走的 ``TARGET_GONE`` 软暂停路径（不进降级链、不重建、旧帧作废）；
- 注入**异常抛出**，验证采集线程不会因为插件实现缺陷而崩掉。

脚本按顺序消费：每一步默认持续 1 次 ``grab``；用尽后按 ``default_op``（默认持续新帧）循环。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from capture.config import CaptureConfig
from capture.frame import (
    BYTES_PER_PIXEL,
    BufferPool,
    FrameSurface,
    GrabResult,
    ProbeResult,
    RawFrame,
    SourceHealth,
    SourceState,
)


class FakeOp(str, Enum):
    """假源可供脚本化的动作。"""

    NEW_FRAME = "new_frame"
    DROP = "drop"
    BLACK = "black"
    FOCUS_LOST = "focus_lost"
    FOCUS_BACK = "focus_back"
    RESIZE = "resize"
    DPI_CHANGE = "dpi_change"
    FAIL = "fail"
    LOST = "lost"
    WINDOW_GONE = "window_gone"
    PROCESS_GONE = "process_gone"
    RAISE = "raise"


@dataclass(frozen=True, slots=True)
class FakeStep:
    """脚本中的一步。``times`` > 1 表示连续重复若干次 ``grab``。"""

    op: FakeOp
    times: int = 1
    width: int | None = None
    height: int | None = None
    dpi: float | None = None
    error: str = ""

    def __post_init__(self) -> None:
        if self.times < 1:
            raise ValueError(f"times 至少为 1，实际 {self.times}")
        if self.op is FakeOp.RESIZE and (not self.width or not self.height):
            raise ValueError("RESIZE 必须给出 width/height")
        if self.op is FakeOp.DPI_CHANGE and self.dpi is None:
            raise ValueError("DPI_CHANGE 必须给出 dpi")


def step(op: FakeOp, times: int = 1, **kwargs: object) -> FakeStep:
    """构造脚本步骤的语法糖。"""
    return FakeStep(op=op, times=times, **kwargs)  # type: ignore[arg-type]


class FakeFrameSource:
    """可脚本化的假采集源。"""

    backend = "fake"
    priority = 900

    def __init__(
        self,
        cfg: CaptureConfig | None = None,
        script: tuple[FakeStep, ...] = (),
        *,
        width: int = 160,
        height: int = 90,
        dpi_scale: float = 1.0,
        with_pixels: bool = True,
        clock: Callable[[], float] | None = None,
        fail_open: bool = False,
        ignore_close: bool = True,
        default_op: FakeOp = FakeOp.NEW_FRAME,
        focus_default: bool = True,
    ) -> None:
        self._cfg = cfg
        self._script = tuple(script)
        self._width = int(width)
        self._height = int(height)
        self._dpi = float(dpi_scale)
        self._with_pixels = bool(with_pixels)
        self._clock = clock or time.monotonic
        self._fail_open = bool(fail_open)
        # 仅用于诊断：默认 close 后仍可被再 open（模拟真实后端可重建）
        self._ignore_close = ignore_close
        self._default_op = default_op
        self._focused = bool(focus_default)

        self._cursor = 0
        self._remain = self._script[0].times if self._script else 0
        self._pool = BufferPool(cfg.buffer_pool_size if cfg else 3)
        self._opened = False
        self._grab_calls = 0
        self._last_error: str | None = None
        self._color = 40  # 非黑灰阶：用于校验"非黑屏"判定

    # ---------------------------------------------------------------- 生命周期

    def probe(self, cfg: object | None = None) -> ProbeResult:
        """假源永远可用；把脚本长度写进 hint 便于排障。"""
        return ProbeResult.ok(backend=self.backend, script_steps=len(self._script))

    def open(self, cfg: object | None = None) -> None:
        if self._fail_open:
            from capture.frame import CaptureOpenError

            raise CaptureOpenError("fake: 强制 open 失败")
        self._opened = True
        self._cursor = 0
        self._remain = self._script[0].times if self._script else 0

    def close(self) -> None:
        if self._ignore_close:
            return
        self._opened = False

    @property
    def health(self) -> SourceHealth:
        return SourceHealth(
            backend=self.backend,
            state=SourceState.OK if self._last_error is None else SourceState.DEGRADED,
            last_error=self._last_error,
        )

    # ---------------------------------------------------------------- 抓取

    def grab(self, deadline_ms: int = 16) -> GrabResult:
        self._grab_calls += 1
        current = self._next_step()
        try:
            return self._apply(current)
        finally:
            self._advance()

    # ---------------------------------------------------------------- 内部

    def _next_step(self) -> FakeStep:
        if not self._script:
            return FakeStep(op=self._default_op)
        return self._script[self._cursor]

    def _advance(self) -> None:
        if not self._script:
            return
        self._remain -= 1
        if self._remain > 0:
            return
        self._cursor = (self._cursor + 1) % len(self._script)
        self._remain = self._script[self._cursor].times

    def _apply(self, current: FakeStep) -> GrabResult:
        op = current.op
        if op is FakeOp.RAISE:
            # 刻意违规抛出：监督器必须隔离，否则采集线程会静默死亡。
            raise RuntimeError(current.error or "fake: 注入异常")
        if op is FakeOp.FAIL:
            self._last_error = current.error or "fake: 注入失败"
            return GrabResult.failed(self._last_error)
        if op is FakeOp.LOST:
            self._last_error = current.error or "fake: 注入链路丢失"
            return GrabResult.lost(self._last_error, hresult=0x887A002A)
        if op is FakeOp.WINDOW_GONE:
            # 对应"窗口被销毁 / 句柄失效"：真实后端由 IsWindow 判定
            self._last_error = current.error or "fake: 目标窗口已销毁（句柄失效）"
            return GrabResult.target_gone(self._last_error)
        if op is FakeOp.PROCESS_GONE:
            # 对应"游戏进程直接消失"：真实后端由 OpenProcess/GetExitCodeProcess 判定
            self._last_error = current.error or "fake: 目标进程已退出 pid=4242"
            return GrabResult.target_gone(self._last_error)
        if op is FakeOp.DROP:
            return GrabResult.no_new_frame("fake: desktop unchanged")
        if op is FakeOp.FOCUS_LOST:
            self._focused = False
            return self._frame(current)
        if op is FakeOp.FOCUS_BACK:
            self._focused = True
            return self._frame(current)
        if op is FakeOp.RESIZE:
            self._width = int(current.width or self._width)
            self._height = int(current.height or self._height)
            return self._frame(current)
        if op is FakeOp.DPI_CHANGE:
            self._dpi = float(current.dpi if current.dpi is not None else self._dpi)
            return self._frame(current)
        if op is FakeOp.BLACK:
            self._last_error = None
            return self._frame(current, luma=0)
        self._last_error = None
        return self._frame(current)

    def _frame(self, current: FakeStep, luma: int | None = None) -> GrabResult:
        width, height = self._width, self._height
        surface: FrameSurface | None = None
        if self._with_pixels:
            stride = width * BYTES_PER_PIXEL
            buffer_id, buf = self._pool.acquire(stride * height)
            value = self._color if luma is None else luma
            buf[: stride * height] = bytes((value, value, value, 255)) * (width * height)
            surface = self._pool.surface(buffer_id, width, height, stride)
        return GrabResult.new_frame(
            RawFrame(
                width=width,
                height=height,
                captured_at=self._clock(),
                window_focused=self._focused,
                client_rect=(0, 0, width, height),
                black_suspect=False,
                dpi_scale=self._dpi,
                surface=surface,
            )
        )


__all__ = ["FakeOp", "FakeStep", "FakeFrameSource", "step"]
