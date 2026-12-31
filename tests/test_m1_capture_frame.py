"""M1 采集层单元测试：帧/像素句柄/缓冲池/亮度判据/契约映射。

全部离线可跑：不建窗口、不开 GPU、不依赖真实桌面。
"""

from __future__ import annotations

import pytest

from capture.config import CaptureConfig
from capture.frame import (
    BYTES_PER_PIXEL,
    BufferPool,
    CapturedFrame,
    FrameSurface,
    GrabResult,
    GrabStatus,
    RawFrame,
)
from capture.supervisor import is_black_surface, measure_luma
from core.contracts import FramePacket


def _surface(width: int = 8, height: int = 4, filler: int = 40, stride: int | None = None) -> FrameSurface:
    """造一张确定性像素图（BGRA8）。"""
    stride = stride or width * BYTES_PER_PIXEL
    pool = BufferPool(1)
    buffer_id, buf = pool.acquire(stride * height)
    if stride == width * BYTES_PER_PIXEL:
        buf[: stride * height] = bytes((filler, filler, filler, 255)) * (width * height)
    else:  # 带行尾填充：填充区写垃圾值，用于验证 stride 是否被正确尊重
        for y in range(height):
            row = y * stride
            buf[row : row + width * BYTES_PER_PIXEL] = bytes((filler, filler, filler, 255)) * width
            buf[row + width * BYTES_PER_PIXEL : row + stride] = b"\x7f" * (
                stride - width * BYTES_PER_PIXEL
            )
    return pool.surface(buffer_id, width, height, stride)


# ---------------------------------------------------------------------------- 像素句柄


def test_surface_stride_is_explicit_not_width_times_4() -> None:
    """stride 必须来自后端，不能假设等于 width*4（否则行尾填充会整帧错位）。"""
    width, height = 8, 4
    padded = width * BYTES_PER_PIXEL + 12
    surface = _surface(width, height, filler=200, stride=padded)
    assert surface.stride == padded
    assert surface.nbytes == padded * height
    # 第 0 行应严格取 width*4 字节，且不带行尾填充
    assert len(surface.row(0)) == width * BYTES_PER_PIXEL
    assert bytes(surface.row(1)) == bytes(surface.row(0))


def test_surface_rejects_too_small_stride() -> None:
    with pytest.raises(ValueError, match="stride 过小"):
        FrameSurface(
            buffer_id=0,
            width=8,
            height=2,
            stride=8 * BYTES_PER_PIXEL - 1,
            pix_fmt="bgra8",
            pixels=memoryview(bytearray(64)),
        )


def test_surface_copy_to_compacts_rows() -> None:
    width, height = 6, 3
    padded = width * BYTES_PER_PIXEL + 8
    surface = _surface(width, height, filler=90, stride=padded)
    dest = bytearray(width * BYTES_PER_PIXEL * height)
    written = surface.copy_to(dest)
    assert written == width * BYTES_PER_PIXEL * height
    tight_row = bytes((90, 90, 90, 255)) * width
    assert bytes(dest[: width * BYTES_PER_PIXEL]) == tight_row
    assert b"\x7f" not in bytes(dest)


# ---------------------------------------------------------------------------- 缓冲池


def test_buffer_pool_round_robin_and_zero_copy() -> None:
    pool = BufferPool(2)
    first_id, first = pool.acquire(16)
    second_id, second = pool.acquire(16)
    assert first_id != second_id
    third_id, third = pool.acquire(16)
    assert third_id == first_id
    assert third is first  # 轮转复用，不新增分配

    surface = pool.surface(first_id, 2, 2, 2 * BYTES_PER_PIXEL)
    # 零拷贝：视图直接指向池内 bytearray，而不是 bytes 副本
    assert isinstance(surface.pixels.obj, bytearray)
    assert surface.pixels.readonly is True


def test_buffer_pool_grows_slot_when_needed() -> None:
    pool = BufferPool(1)
    buffer_id, buf = pool.acquire(8)
    assert len(buf) == 8
    buffer_id2, buf2 = pool.acquire(64)
    assert buffer_id2 == buffer_id
    assert len(buf2) >= 64


def test_buffer_pool_rejects_zero_capacity() -> None:
    with pytest.raises(ValueError):
        BufferPool(0)


# ---------------------------------------------------------------------------- 抓取结果


def test_grab_result_invariants() -> None:
    with pytest.raises(ValueError, match="NEW_FRAME 必须携带"):
        GrabResult(status=GrabStatus.NEW_FRAME)
    raw = RawFrame(width=4, height=2, captured_at=1.0, window_focused=True, client_rect=(0, 0, 4, 2))
    with pytest.raises(ValueError, match="不应携带"):
        GrabResult(status=GrabStatus.NO_NEW_FRAME, frame=raw)


def test_grab_result_no_new_frame_is_not_failure() -> None:
    """WAIT_TIMEOUT 语义：无新帧是正常状态，不是 failed/lost。"""
    result = GrabResult.no_new_frame()
    assert result.status is GrabStatus.NO_NEW_FRAME
    assert result.frame is None


# ---------------------------------------------------------------------------- 亮度判据


def test_measure_luma_black_versus_bright() -> None:
    black = _surface(16, 16, filler=0)
    bright = _surface(16, 16, filler=180)
    mean_black, std_black = measure_luma(black, 8)
    mean_bright, std_bright = measure_luma(bright, 8)
    assert mean_black == pytest.approx(0.0, abs=0.5)
    assert std_black == pytest.approx(0.0, abs=0.5)
    assert mean_bright == pytest.approx(180.0, abs=1.0)
    assert std_bright == pytest.approx(0.0, abs=1.0)


def test_is_black_surface_respects_thresholds() -> None:
    cfg = CaptureConfig()
    assert is_black_surface(_surface(16, 16, filler=0), cfg) is True
    assert is_black_surface(_surface(16, 16, filler=120), cfg) is False


def test_dark_but_noisy_is_not_black() -> None:
    """"暗但高方差"（过场/暗场景）不应被判成黑屏——单看平均亮度会误杀。"""
    cfg = CaptureConfig()
    width = height = 16
    stride = width * BYTES_PER_PIXEL
    pool = BufferPool(1)
    buffer_id, buf = pool.acquire(stride * height)
    for y in range(height):
        for x in range(width):
            value = 0 if (x + y) % 2 == 0 else 60
            off = y * stride + x * BYTES_PER_PIXEL
            buf[off : off + 4] = bytes((value, value, value, 255))
    surface = pool.surface(buffer_id, width, height, stride)
    mean, std = measure_luma(surface, 8)
    assert mean < cfg.black_luma_threshold + 10
    assert std > cfg.black_var_threshold
    assert is_black_surface(surface, cfg) is False


# ---------------------------------------------------------------------------- 契约映射


def test_captured_frame_metadata_matches_frame_packet_only() -> None:
    """元信息必须严格挂在 FramePacket 上，附加语义不进契约。"""
    raw = RawFrame(
        width=64,
        height=32,
        captured_at=123.0,
        window_focused=True,
        client_rect=(0, 0, 64, 32),
        dpi_scale=1.25,
        surface=_surface(64, 32),
    )
    packet = FramePacket(
        frame_seq=7,
        captured_at=raw.captured_at,
        width=raw.width,
        height=raw.height,
        is_black=False,
        window_focused=raw.window_focused,
        source_name="fake",
    )
    frame = CapturedFrame(packet=packet, content_seq=3, stale=False, generation=2, surface=raw.surface)
    assert isinstance(frame.packet, FramePacket)
    assert frame.seq == 7
    assert frame.content_seq == 3
    assert frame.generation == 2
    assert frame.black_suspect is False
    assert frame.age_ms(123.5) == pytest.approx(500.0, abs=0.001)
    # 契约里不允许出现像素字段
    assert not any("pixels" in f for f in FramePacket.__dataclass_fields__)
