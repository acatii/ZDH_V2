"""帧访问层：把帧缓冲变成**零拷贝** ndarray 视图，并解析 ROI。

与 capture 的关系：``capture.frame.CapturedFrame`` 已落地，但它是"嵌套"形态
（``packet`` 元信息 + ``content_seq/stale/generation`` + ``surface`` 像素句柄），
而感知只想要一个**扁平只读帧视图**。因此本模块用结构化 Protocol（``FrameLike``）
消费扁平字段，**不 import capture**：
1. 解耦：感知不需要知道 DXGI/DPI 语义，也不必跟随 capture 的字段重构而改；
2. 可回放/可测：离线回放与 ``perception.synth`` 的合成帧天然满足同一协议。
字段对应关系（拍平适配由 capture/runtime 侧的适配器负责，**当前尚未提供**）：
``surface.pixels`` → ``buf``、``surface.stride`` → ``stride``、
``surface.pix_fmt`` → ``fmt``、``packet.captured_at`` → ``captured_at``、
``packet.frame_seq`` → ``frame_seq``、``packet.is_black`` → ``black_suspect``、
``packet.client_rect`` / ``packet.width`` / ``packet.height`` → 同名字段。

两条硬约束：
1. **stride 陷阱**：DXGI 的 stride 常大于 ``width*4``（按 256B 对齐）。构造视图必须显式给
   strides，否则 ROI 会整幅斜切错位——"识别全错却不报错"的最隐蔽来源。
2. **不跨帧持有**：``view`` / ``BgrScratch.grab()`` 返回的对象只在本 tick 内有效，
   禁止存进 ``LatestSlot`` 或任何跨帧缓存。
"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import numpy as np

from perception.snapshot import Reason

BGRA8 = "BGRA8"
_QPC_FALLBACK_FREQ = 10_000_000  # Windows QPC 的默认频率（绝大多数机器）
_QPC_FREQ: int | None = None


@runtime_checkable
class FrameLike(Protocol):
    """感知消费的最小帧契约（字段名对齐 capture.Frame 的设计）。"""

    buf: Any  # memoryview(BGRA8)，由 capture 释放
    width: int
    height: int
    stride: int
    fmt: str
    content_seq: int
    generation: int
    stale: bool
    black_suspect: bool
    frame_seq: int
    captured_at: float
    client_rect: tuple[int, int, int, int]
    dpi_scale: float
    backend: str


def qpc_frequency() -> int:
    """QueryPerformanceFrequency（缓存）；非 Windows 退回 10MHz 约定值。"""
    global _QPC_FREQ
    if _QPC_FREQ is None:
        freq = _QPC_FALLBACK_FREQ
        if sys.platform == "win32":
            try:  # pragma: no cover - 依赖具体平台的系统调用
                value = ctypes.c_longlong()
                if ctypes.windll.kernel32.QueryPerformanceFrequency(ctypes.byref(value)):  # type: ignore[attr-defined]
                    freq = int(value.value)
            except Exception:
                freq = _QPC_FALLBACK_FREQ
        _QPC_FREQ = freq
    return _QPC_FREQ


def frame_captured_at(frame: FrameLike) -> float:
    """帧的采集时刻（单调秒）。

    优先 ``captured_at``（capture 已换算的 float 秒）；缺失时按 ``ts_qpc`` / QPC 频率换算，
    保证"采集侧给 tick、感知侧要秒"的过渡期不必改两处。
    """
    captured_at = getattr(frame, "captured_at", None)
    if (
        isinstance(captured_at, (int, float))
        and not isinstance(captured_at, bool)
        and np.isfinite(captured_at)
        and captured_at >= 0
    ):
        return float(captured_at)
    ts_qpc = getattr(frame, "ts_qpc", None)
    if isinstance(ts_qpc, int) and ts_qpc >= 0:
        return ts_qpc / qpc_frequency()
    raise ValueError("帧缺少可用时间戳（captured_at / ts_qpc 均缺失）")


def to_bgra_view(frame: FrameLike) -> np.ndarray:
    """把帧缓冲转成 ``(h, w, 4)`` 的 uint8 只读视图（零拷贝，含 stride 处理）。"""
    width = int(frame.width)
    height = int(frame.height)
    if width <= 0 or height <= 0:
        raise ValueError(f"非法帧尺寸: {width}x{height}")
    stride = int(getattr(frame, "stride", 0) or 0)
    if stride <= 0:
        stride = width * 4
    if stride < width * 4:
        raise ValueError(f"stride({stride}) 小于 width*4({width * 4})，视图会错位")
    buf = frame.buf
    view = memoryview(buf)
    if view.itemsize != 1 or view.ndim != 1:
        try:
            view = view.cast("B")
        except TypeError as exc:  # pragma: no cover - 非连续缓冲属于 capture 侧违约
            raise ValueError(f"帧缓冲无法按字节视图解释: {exc}") from exc
    required = stride * (height - 1) + width * 4
    if view.nbytes < required:
        raise ValueError(f"帧缓冲过短：需要 {required} 字节，实际 {view.nbytes} 字节")
    return np.ndarray(
        shape=(height, width, 4),
        dtype=np.uint8,
        buffer=view,
        strides=(stride, 4, 1),
    )


@dataclass(frozen=True, slots=True)
class RoiBox:
    """已裁剪到画面内、并应用过 inset 的矩形（``x1/y1`` 为开区间）。"""

    x0: int
    y0: int
    x1: int
    y1: int
    clipped: bool = False

    @property
    def w(self) -> int:
        return self.x1 - self.x0

    @property
    def h(self) -> int:
        return self.y1 - self.y0


def resolve_roi(roi: Any, width: int, height: int) -> tuple[RoiBox | None, Reason | None]:
    """把标定 ROI 裁剪到画面内。

    返回 ``(box, None)``：``box.clipped=True`` 表示被窗口边缘裁切（比例/配准基准可能失效，
    由调用方决定是否直接判空）；返回 ``(None, Reason.ROI_OUT_OF_BOUNDS)`` 表示完全在画面外。
    """
    inset = int(getattr(roi, "inset", 0) or 0)
    x0 = int(roi.x) + inset
    y0 = int(roi.y) + inset
    x1 = int(roi.x) + int(roi.w) - inset
    y1 = int(roi.y) + int(roi.h) - inset
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None, Reason.ROI_OUT_OF_BOUNDS
    if x1 <= 0 or y1 <= 0 or x0 >= width or y0 >= height:
        return None, Reason.ROI_OUT_OF_BOUNDS
    cx0 = max(0, x0)
    cy0 = max(0, y0)
    cx1 = min(width, x1)
    cy1 = min(height, y1)
    if cx1 - cx0 < 1 or cy1 - cy0 < 1:
        return None, Reason.ROI_OUT_OF_BOUNDS
    clipped = (cx0, cy0, cx1, cy1) != (x0, y0, x1, y1)
    return RoiBox(cx0, cy0, cx1, cy1, clipped), None


class BgrScratch:
    """预分配的 BGR 连续缓冲：按 ROI 尺寸复用，避免每帧 ``np.zeros``。

    OpenCV 没有 ``BGRA2HSV``，丢 A 通道这一步必须在拷贝时完成；本类就是"唯一允许的
    ROI 拷贝"发生地（单 ROI ≤ 30KB）。
    """

    __slots__ = ("_buf",)

    def __init__(self) -> None:
        self._buf: np.ndarray | None = None

    def reset(self) -> None:
        """释放缓冲（分辨率/DPI 变化时调用，避免旧尺寸残留）。"""
        self._buf = None

    def grab(self, view: np.ndarray, box: RoiBox) -> np.ndarray:
        """把 ``view[box]`` 的 BGR 三通道拷进 scratch 并返回（内容在下一次 grab 前有效）。"""
        h = box.h
        w = box.w
        buf = self._buf
        if buf is None or buf.shape[0] != h or buf.shape[1] != w:
            buf = np.empty((h, w, 3), dtype=np.uint8)
            self._buf = buf
        np.copyto(buf, view[box.y0 : box.y1, box.x0 : box.x1, :3])
        return buf
