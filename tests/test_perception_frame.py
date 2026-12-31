"""帧访问层测试：stride 处理、缓冲长度校验、ROI 裁剪语义。

stride 是"识别全错但不报错"的最隐蔽来源，因此这里用**带 padding** 的缓冲做断言。
"""

from __future__ import annotations

import numpy as np
import pytest

from perception.calib.loader import Roi
from perception.frame import (
    BgrScratch,
    RoiBox,
    frame_captured_at,
    qpc_frequency,
    resolve_roi,
    to_bgra_view,
)
from perception.snapshot import Reason
from perception.synth import make_frame


def _rgb_frame(width: int, height: int, stride: int = 0):
    """构造每列颜色都不同的图像，便于验证 stride 是否被正确解释。"""
    image = np.zeros((height, width, 3), dtype=np.uint8)
    for x in range(width):
        image[:, x] = (x % 256, (x * 3) % 256, (x * 7) % 256)
    return image, make_frame(image, captured_at=1.0, stride=stride)


def test_bgra_view_with_padded_stride() -> None:
    image, frame = _rgb_frame(6, 4, stride=6 * 4 + 12)
    view = to_bgra_view(frame)
    assert view.shape == (4, 6, 4)
    assert frame.stride > frame.width * 4
    np.testing.assert_array_equal(view[:, :, :3], image)
    assert int(view[0, 0, 3]) == 255  # A 通道被补成不透明


def test_bgra_view_tight_stride() -> None:
    image, frame = _rgb_frame(5, 3)
    view = to_bgra_view(frame)
    assert view.strides[0] == 5 * 4
    np.testing.assert_array_equal(view[:, :, :3], image)


def test_short_buffer_rejected() -> None:
    image, frame = _rgb_frame(5, 3)
    broken = type(frame)(
        buf=memoryview(bytes(10)),
        width=frame.width,
        height=frame.height,
        stride=frame.stride,
        fmt=frame.fmt,
        content_seq=0,
        generation=1,
        stale=False,
        black_suspect=False,
        frame_seq=0,
        captured_at=1.0,
        client_rect=frame.client_rect,
        dpi_scale=1.0,
        backend="synthetic",
    )
    with pytest.raises(ValueError, match="缓冲过短"):
        to_bgra_view(broken)


def test_invalid_stride_rejected() -> None:
    image, frame = _rgb_frame(5, 3)
    with pytest.raises(ValueError, match="stride"):
        to_bgra_view(
            type(frame)(
                buf=frame.buf,
                width=frame.width,
                height=frame.height,
                stride=frame.width * 4 - 4,
                fmt=frame.fmt,
                content_seq=0,
                generation=1,
                stale=False,
                black_suspect=False,
                frame_seq=0,
                captured_at=1.0,
                client_rect=frame.client_rect,
                dpi_scale=1.0,
                backend="synthetic",
            )
        )


def test_resolve_roi_applies_inset() -> None:
    roi = Roi(x=10, y=20, w=100, h=16, inset=2, fill_dir="ltr")
    box, reason = resolve_roi(roi, 1280, 720)
    assert reason is None and box is not None
    assert (box.x0, box.y0, box.x1, box.y1) == (12, 22, 108, 34)
    assert not box.clipped


def test_resolve_roi_clipped_at_window_edge() -> None:
    roi = Roi(x=1200, y=0, w=200, h=10, inset=0, fill_dir="ltr")
    box, reason = resolve_roi(roi, 1280, 720)
    assert reason is None and box is not None
    assert box.clipped and box.x1 == 1280


def test_resolve_roi_fully_outside() -> None:
    roi = Roi(x=2000, y=0, w=100, h=10, inset=0, fill_dir="ltr")
    box, reason = resolve_roi(roi, 1280, 720)
    assert box is None and reason is Reason.ROI_OUT_OF_BOUNDS


def test_bgr_scratch_reuses_buffer() -> None:
    image, frame = _rgb_frame(8, 6)
    view = to_bgra_view(frame)
    scratch = BgrScratch()
    first = scratch.grab(view, RoiBox(0, 0, 4, 3))
    second = scratch.grab(view, RoiBox(0, 0, 4, 3))
    assert first is second  # 预分配复用，不是每帧 np.zeros
    np.testing.assert_array_equal(first, image[:3, :4])
    third = scratch.grab(view, RoiBox(0, 0, 5, 3))
    assert third.shape == (3, 5, 3)


def test_frame_captured_at_prefers_float_seconds() -> None:
    _, frame = _rgb_frame(4, 3)
    assert frame_captured_at(frame) == pytest.approx(1.0)


def test_frame_captured_at_from_qpc_ticks() -> None:
    class _QpcOnly:
        ts_qpc = qpc_frequency() * 2  # 2 秒

    assert frame_captured_at(_QpcOnly()) == pytest.approx(2.0, rel=1e-6)


def test_frame_without_timestamp_rejected() -> None:
    class _NoTime:
        pass

    with pytest.raises(ValueError, match="时间戳"):
        frame_captured_at(_NoTime())
