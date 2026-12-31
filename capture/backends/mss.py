"""mss 兜底后端：底层同样是屏幕 BitBlt，跨版本稳定，但**要求窗口在前台可见**。

可选依赖：``mss``。未安装时本后端 ``probe`` 直接返回不可用（不影响降级链其它后端）。
"""

from __future__ import annotations

import time
from typing import ClassVar

import capture.win32 as w32
from capture.config import CaptureConfig
from capture.frame import (
    BYTES_PER_PIXEL,
    BufferPool,
    CaptureOpenError,
    FrameSurface,
    GrabResult,
    ProbeResult,
    RawFrame,
    SourceHealth,
    SourceState,
)


class MssSource:
    """基于 mss 的整屏抓取（按目标窗口矩形裁剪）。"""

    backend = "mss"
    priority = 30

    def __init__(self, cfg: CaptureConfig) -> None:
        self._cfg = cfg
        self._pool = BufferPool(cfg.buffer_pool_size)
        self._sct = None
        self._rect: tuple[int, int, int, int] | None = None
        self._hwnd = 0
        self._pid = 0
        self._opened = False
        self._last_error: str | None = None

    # ---------------------------------------------------------------- 生命周期

    def probe(self, cfg: CaptureConfig | None = None) -> ProbeResult:
        """探测：Windows + mss 已安装 + 能定位目标矩形。"""
        if not w32.IS_WINDOWS:
            return ProbeResult.unavailable("非 Windows 平台")
        try:
            import mss  # noqa: F401
        except Exception as exc:  # noqa: BLE001 - 缺可选依赖属正常情况
            return ProbeResult.unavailable(f"未安装 mss: {exc}")
        cfg = cfg or self._cfg
        hwnd = 0
        if cfg.window_title_keyword or cfg.window_class:
            hwnd = w32.find_window(cfg.window_title_keyword, cfg.window_class)
            if not hwnd:
                return ProbeResult.unavailable("未找到目标窗口")
            if w32.is_minimized(hwnd):
                return ProbeResult.unavailable("目标窗口已最小化")
        rect = w32.client_rect_on_screen(hwnd)
        if rect is None:
            return ProbeResult.unavailable("无法解析目标矩形（窗口不存在或已最小化）")
        return ProbeResult.ok(rect=rect)

    def open(self, cfg: CaptureConfig | None = None) -> None:
        """建立 mss 实例并缓存目标窗口/矩形（窗口只在 open 时定位一次）。"""
        if not w32.IS_WINDOWS:
            raise CaptureOpenError("mss: 非 Windows 平台不可用")
        cfg = cfg or self._cfg
        try:
            import mss
        except Exception as exc:  # noqa: BLE001
            raise CaptureOpenError(f"mss: 导入失败 {exc}") from exc
        hwnd = 0
        if cfg.window_title_keyword or cfg.window_class:
            hwnd = w32.find_window(cfg.window_title_keyword, cfg.window_class)
            if not hwnd:
                raise CaptureOpenError("mss: 未找到目标窗口")
        self._hwnd = int(hwnd)
        self._pid = w32.window_pid(hwnd) if hwnd else 0
        rect = self._resolve_rect()
        if rect is None:
            raise CaptureOpenError("mss: 无法解析目标矩形")
        self._sct = mss.mss()
        self._rect = rect
        self._opened = True
        self._last_error = None

    def close(self) -> None:
        """幂等关闭。"""
        if self._sct is not None:
            try:
                self._sct.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响上层
                pass
        self._sct = None
        self._rect = None
        self._hwnd = 0
        self._pid = 0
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
        """抓一帧：mss 出 BGRA 字节，直接拷进池化缓冲。"""
        if not self._opened or self._sct is None or self._rect is None:
            return GrabResult.failed("mss: 未 open")
        # 目标存活：窗口销毁 / 进程退出 → TARGET_GONE（软暂停，不进降级链）。
        target = w32.check_target(self._hwnd, self._pid)
        if target is w32.TargetStatus.WINDOW_GONE:
            self._last_error = "mss: 目标窗口已销毁（句柄失效）"
            return GrabResult.target_gone(self._last_error)
        if target is w32.TargetStatus.PROCESS_GONE:
            self._last_error = f"mss: 目标进程已退出 pid={self._pid}"
            return GrabResult.target_gone(self._last_error)
        rect = self._resolve_rect()
        if rect is None:
            if self._hwnd and not w32.is_window(self._hwnd):
                self._last_error = "mss: 目标窗口已销毁（矩形解析失败）"
                return GrabResult.target_gone(self._last_error)
            return GrabResult.failed("mss: 目标矩形失效（窗口最小化或不可见）")
        self._rect = rect
        left, top, right, bottom = rect
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            return GrabResult.failed("mss: 目标矩形为空")
        try:
            shot = self._sct.grab(
                {"left": left, "top": top, "width": width, "height": height}
            )
            stride = width * BYTES_PER_PIXEL
            buffer_id, buf = self._pool.acquire(stride * height)
            buf[: stride * height] = bytes(shot.bgra)
            surface: FrameSurface = self._pool.surface(buffer_id, width, height, stride)
        except Exception as exc:  # noqa: BLE001 - 第三方库异常一律降级为失败
            self._last_error = f"mss: {exc}"
            return GrabResult.failed(self._last_error)
        self._last_error = None
        return GrabResult.new_frame(
            RawFrame(
                width=width,
                height=height,
                captured_at=time.monotonic(),
                window_focused=w32.is_foreground(self._hwnd),
                client_rect=(0, 0, width, height),
                dpi_scale=w32.dpi_scale_for_window(self._hwnd),
                surface=surface,
            )
        )

    # ---------------------------------------------------------------- 内部

    def _resolve_rect(self) -> tuple[int, int, int, int] | None:
        """解析目标矩形：有窗口取客户区（最小化视为不可用），无窗口取整屏。

        窗口句柄在 ``open`` 时缓存，因此这里不再做 EnumWindows 扫描（原来每帧扫一次）。
        """
        if self._hwnd:
            if w32.is_minimized(self._hwnd):
                return None
            return w32.client_rect_on_screen(self._hwnd)
        return w32.client_rect_on_screen(0)


__all__ = ["MssSource"]
