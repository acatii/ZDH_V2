"""GDI 系兜底后端：BitBlt（次选，约 4ms）与 PrintWindow（兜底）。

共同前提（写入文档 §1.4 的已知限制）：二者都**依赖窗口可见**——窗口被遮挡、最小化或
使用独占全屏时，拿到的可能是黑图/残影/别人的画面。因此它们只做兜底，不做首选。

共同约束：
- 每次 ``grab`` 自建/自删 DC 与位图（约 0.1ms 开销），避免长期持有 GDI 句柄造成泄漏；
- ``GetDIBits`` 用 **负 biHeight** 取自上而下排列，``stride = width * 4``（32bpp 天然对齐）；
- PrintWindow 对 D3D 渲染的客户端常返回白/黑图，且可能卡在窗口线程，故加超时放弃。
"""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes
from typing import ClassVar

import capture.win32 as w32
from capture.config import CaptureConfig
from capture.frame import (
    BufferPool,
    BYTES_PER_PIXEL,
    CaptureOpenError,
    FrameSurface,
    GrabResult,
    ProbeResult,
    RawFrame,
    SourceHealth,
    SourceState,
)


class _BITMAPINFOHEADER(ctypes.Structure):
    """BITMAPINFO 只用头，颜色表在 32bpp 下不需要。"""

    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _GdiSourceBase:
    """BitBlt / PrintWindow 的公共实现骨架。"""

    backend: ClassVar[str] = "gdi"
    priority: ClassVar[int] = 30

    def __init__(self, cfg: CaptureConfig) -> None:
        self._cfg = cfg
        self._pool = BufferPool(cfg.buffer_pool_size)
        self._hwnd = 0
        self._pid = 0
        self._opened = False
        self._last_error: str | None = None
        self._rebuild_count = 0
        self._grab_ms: list[float] = []

    # ---------------------------------------------------------------- 生命周期

    def probe(self, cfg: CaptureConfig | None = None) -> ProbeResult:
        """可用性探测：Windows + 能定位到目标（有窗口关键字时需要窗口真实存在）。"""
        if not w32.IS_WINDOWS:
            return ProbeResult.unavailable("非 Windows 平台")
        cfg = cfg or self._cfg
        if not cfg.window_title_keyword and not cfg.window_class:
            # 无窗口模式：整屏采集，供自检/单测使用。
            return ProbeResult.ok(mode="fullscreen")
        hwnd = w32.find_window(cfg.window_title_keyword, cfg.window_class)
        if not hwnd:
            return ProbeResult.unavailable(
                f"未找到窗口 keyword={cfg.window_title_keyword!r} class={cfg.window_class!r}"
            )
        return ProbeResult.ok(mode="window", hwnd=hwnd)

    def open(self, cfg: CaptureConfig | None = None) -> None:
        """解析并缓存目标窗口句柄；找不到即失败（由监督器降级）。"""
        if not w32.IS_WINDOWS:
            raise CaptureOpenError(f"{self.backend}: 非 Windows 平台不可用")
        cfg = cfg or self._cfg
        hwnd = 0
        if cfg.window_title_keyword or cfg.window_class:
            hwnd = w32.find_window(cfg.window_title_keyword, cfg.window_class)
            if not hwnd:
                raise CaptureOpenError(
                    f"{self.backend}: 未找到目标窗口 keyword={cfg.window_title_keyword!r}"
                )
        self._hwnd = hwnd
        # pid 只在这一刻查一次：之后每帧只做 IsWindow + OpenProcess，省掉一次系统调用。
        self._pid = w32.window_pid(hwnd) if hwnd else 0
        self._opened = True
        self._last_error = None

    def close(self) -> None:
        """幂等释放：本实现不常驻 GDI 句柄，只需复位状态。"""
        self._opened = False
        self._hwnd = 0
        self._pid = 0

    @property
    def health(self) -> SourceHealth:
        avg = sum(self._grab_ms) / len(self._grab_ms) if self._grab_ms else 0.0
        p99 = 0.0
        if self._grab_ms:
            ordered = sorted(self._grab_ms)
            p99 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))]
        return SourceHealth(
            backend=self.backend,
            state=SourceState.OK if self._last_error is None else SourceState.DEGRADED,
            last_error=self._last_error,
            rebuild_count=self._rebuild_count,
            grab_ms_avg=avg,
            grab_ms_p99=p99,
        )

    # ---------------------------------------------------------------- 抓取

    def grab(self, deadline_ms: int = 16) -> GrabResult:
        """抓一帧。任何失败都用 ``GrabResult`` 表达，绝不抛给采集线程。"""
        started = time.perf_counter()
        try:
            if not self._opened:
                return GrabResult.failed(f"{self.backend}: 未 open")
            # 目标存活：窗口被销毁 / 进程已退出 → TARGET_GONE（软暂停，不进降级链）。
            status = w32.check_target(self._hwnd, self._pid)
            if status is w32.TargetStatus.WINDOW_GONE:
                self._last_error = f"{self.backend}: 目标窗口已销毁（句柄失效）"
                return GrabResult.target_gone(self._last_error)
            if status is w32.TargetStatus.PROCESS_GONE:
                self._last_error = f"{self.backend}: 目标进程已退出 pid={self._pid}"
                return GrabResult.target_gone(self._last_error)
            if self._hwnd and w32.is_minimized(self._hwnd):
                return GrabResult.failed(f"{self.backend}: 窗口已最小化")
            rect = w32.client_rect_on_screen(self._hwnd)
            if rect is None:
                if self._hwnd and not w32.is_window(self._hwnd):
                    # 两次调用之间窗口被销毁：仍按目标消失处理，不能算"尺寸为 0"。
                    self._last_error = f"{self.backend}: 目标窗口已销毁（取客户区失败）"
                    return GrabResult.target_gone(self._last_error)
                return GrabResult.failed(f"{self.backend}: 客户区尺寸为 0")
            left, top, right, bottom = rect
            width, height = right - left, bottom - top
            return self._capture(width, height, left, top, deadline_ms)
        except OSError as exc:  # pragma: no cover - 依赖系统调用
            return GrabResult.failed(f"{self.backend}: {exc}")
        finally:
            self._grab_ms.append((time.perf_counter() - started) * 1000.0)
            if len(self._grab_ms) > 240:
                del self._grab_ms[:120]

    # ---------------------------------------------------------------- 子类实现

    def _capture(
        self, width: int, height: int, left: int, top: int, deadline_ms: int
    ) -> GrabResult:
        raise NotImplementedError

    # ---------------------------------------------------------------- 工具

    def _gdi_capture(self, width: int, height: int, painter) -> GrabResult:
        """建立 DC/位图 → 交给 painter 绘制 → GetDIBits 拷进池化缓冲。"""
        u, g, _ = w32._libs()
        src_dc = u.GetDC(wintypes.HWND(self._hwnd))
        if not src_dc:
            return GrabResult.failed(f"{self.backend}: GetDC 失败")
        mem_dc = None
        bitmap = None
        old_obj = None
        try:
            mem_dc = g.CreateCompatibleDC(src_dc)
            if not mem_dc:
                return GrabResult.failed(f"{self.backend}: CreateCompatibleDC 失败")
            bitmap = g.CreateCompatibleBitmap(src_dc, width, height)
            if not bitmap:
                return GrabResult.failed(f"{self.backend}: CreateCompatibleBitmap 失败")
            old_obj = g.SelectObject(mem_dc, bitmap)

            drawn = painter(mem_dc, src_dc)
            if not drawn:
                return GrabResult.failed(f"{self.backend}: 绘制失败（窗口不可见或被遮挡）")

            stride = width * BYTES_PER_PIXEL
            buffer_id, buf = self._pool.acquire(stride * height)
            target = (ctypes.c_char * (stride * height)).from_buffer(buf)

            header = _BITMAPINFOHEADER()
            header.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            header.biWidth = width
            header.biHeight = -height  # 负值 = 自上而下，避免逐行翻转
            header.biPlanes = 1
            header.biBitCount = 32
            header.biCompression = w32.BI_RGB
            header.biSizeImage = stride * height

            lines = g.GetDIBits(
                mem_dc,
                bitmap,
                0,
                height,
                ctypes.cast(target, ctypes.c_void_p),
                ctypes.byref(header),
                w32.DIB_RGB_COLORS,
            )
            if lines == 0:
                return GrabResult.failed(f"{self.backend}: GetDIBits 返回 0 行")
            surface: FrameSurface = self._pool.surface(buffer_id, width, height, stride)
            return GrabResult.new_frame(
                RawFrame(
                    width=width,
                    height=height,
                    captured_at=time.monotonic(),
                    window_focused=w32.is_foreground(self._hwnd),
                    client_rect=(0, 0, width, height),
                    black_suspect=False,
                    dpi_scale=w32.dpi_scale_for_window(self._hwnd),
                    surface=surface,
                )
            )
        finally:
            if mem_dc and old_obj:
                g.SelectObject(mem_dc, old_obj)
            if bitmap:
                g.DeleteObject(bitmap)
            if mem_dc:
                g.DeleteDC(mem_dc)
            u.ReleaseDC(wintypes.HWND(self._hwnd), src_dc)


class BitBltSource(_GdiSourceBase):
    """BitBlt 抓屏：约 4ms，依赖窗口可见。"""

    backend = "bitblt"
    priority = 20

    def _capture(
        self, width: int, height: int, left: int, top: int, deadline_ms: int
    ) -> GrabResult:
        flags = w32.SRCCOPY | w32.CAPTUREBLT

        def _paint(mem_dc: int, src_dc: int) -> bool:
            u, g, _ = w32._libs()
            hwnd = wintypes.HWND(self._hwnd)
            if self._hwnd:
                pt = wintypes.POINT(0, 0)
                u.ClientToScreen(hwnd, ctypes.byref(pt))
                return bool(
                    g.BitBlt(
                        mem_dc, 0, 0, width, height, src_dc, int(pt.x), int(pt.y), flags
                    )
                )
            return bool(g.BitBlt(mem_dc, 0, 0, width, height, src_dc, left, top, flags))

        return self._gdi_capture(width, height, _paint)


class PrintWindowSource(_GdiSourceBase):
    """PrintWindow 抓屏：能拿被遮挡内容，但对 D3D 客户端常白屏/黑屏，且可能卡住。"""

    backend = "printwindow"
    priority = 30

    # PrintWindow 卡死的兜底时长；超过即放弃该线程（abandon 语义，句柄由 GC 回收）。
    PRINT_TIMEOUT_MS = 120

    def _capture(
        self, width: int, height: int, left: int, top: int, deadline_ms: int
    ) -> GrabResult:
        if not self._hwnd:
            # 无窗口模式退化为整屏 BitBlt（PrintWindow 无处可打）。
            flags = w32.SRCCOPY | w32.CAPTUREBLT

            def _paint_full(mem_dc: int, src_dc: int) -> bool:
                _, g, _ = w32._libs()
                return bool(g.BitBlt(mem_dc, 0, 0, width, height, src_dc, left, top, flags))

            return self._gdi_capture(width, height, _paint_full)

        result: dict[str, bool] = {}

        def _paint_pw(mem_dc: int, src_dc: int) -> bool:  # pragma: no cover - 需真实窗口
            u, _, _ = w32._libs()
            ok = bool(
                u.PrintWindow(
                    wintypes.HWND(self._hwnd), wintypes.HDC(mem_dc), w32.PW_RENDERFULLCONTENT
                )
            )
            result["ok"] = ok
            return ok

        # PrintWindow 可能永久阻塞在目标窗口的 UI 线程上：用一次性线程 + join 超时。
        holder: dict[str, GrabResult] = {}

        def _worker() -> None:  # pragma: no cover - 需真实窗口
            try:
                holder["r"] = self._gdi_capture(width, height, _paint_pw)
            except Exception as exc:  # noqa: BLE001 - 工作线程内兜底
                from capture.frame import GrabResult as _GR

                holder["r"] = _GR.failed(f"printwindow: {exc}")

        thread = threading.Thread(target=_worker, name="capture-printwindow", daemon=True)
        thread.start()
        thread.join(max(self.PRINT_TIMEOUT_MS, deadline_ms) / 1000.0)
        if thread.is_alive():  # pragma: no cover - 需真实卡死场景
            return GrabResult.lost("printwindow: 超时（窗口线程阻塞），已放弃本次抓取")
        return holder.get("r") or GrabResult.failed("printwindow: 无结果")


__all__ = ["BitBltSource", "PrintWindowSource"]
