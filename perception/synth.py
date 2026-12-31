"""纯内存合成帧：**无真机也能在 CI 跑通整条快线**的驱动入口。

用途：
1. CI 回归：合成"血条 62% + 小地图白框黄点 + 名字标签"的帧，断言快线输出；
2. 算法调参：把 `hp` / `minimap_offset` / `dots` 当旋钮，验证判空与阈值行为；
3. 校准演示：把合成帧喂给标定工具做可视化预览。

**它不是实机结果**：合成帧只验证"算法在已知输入上算得对"，不能替代真实素材
（真实素材缺口见交付汇报）。所有颜色都刻意选在标定 HSV 区间内，超出区间即应判空。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np

from perception.calib.loader import Calib, Roi

#: 与标定 HSV 区间对齐的合成颜色（BGR）：
HP_FILL = (0, 0, 255)  # 纯红：H=0，落在 hp 双区间第一段
MP_FILL = (255, 0, 0)  # 纯蓝：H=120，落在 mp 区间
DOT_FILL = (0, 255, 255)  # 纯黄：H=30，落在 minimap_dot 区间
BORDER_FILL = (255, 255, 255)  # 白框
TEXT_FILL = (245, 245, 245)  # 名字标签（亮、低饱和）
BACKGROUND = (35, 35, 35)  # 场景底色（暗、低饱和）
BAR_EMPTY = (40, 40, 40)  # 血条未填充部分


@dataclass(frozen=True, slots=True)
class SyntheticFrame:
    """实现 ``FrameLike`` 的内存帧（字段名与 capture.Frame 对齐）。"""

    buf: memoryview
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


def blank_scene(width: int = 1280, height: int = 720) -> np.ndarray:
    """纯色背景（BGR uint8）。"""
    image = np.empty((height, width, 3), dtype=np.uint8)
    image[:, :] = BACKGROUND
    return image


def noise_background(width: int, height: int, *, seed: int = 7) -> np.ndarray:
    """确定性噪声背景（灰度级），给小地图/地形配准提供纹理。"""
    rng = np.random.default_rng(seed)
    gray = rng.integers(40, 180, size=(height, width), dtype=np.uint8)
    return np.repeat(gray[:, :, None], 3, axis=2)


def shift_image(image: np.ndarray, dx: int, dy: int) -> np.ndarray:
    """整体平移（环形），用于模拟"画面内容移动了 dx, dy"。"""
    return np.roll(np.roll(image, int(dy), axis=0), int(dx), axis=1)


def paint_rect(
    image: np.ndarray, x: int, y: int, w: int, h: int, color: tuple[int, int, int]
) -> None:
    """在图上填一块矩形（自动裁剪到画面内）。"""
    height, width = image.shape[:2]
    x0 = max(0, int(x))
    y0 = max(0, int(y))
    x1 = min(width, int(x) + int(w))
    y1 = min(height, int(y) + int(h))
    if x1 > x0 and y1 > y0:
        image[y0:y1, x0:x1] = color


def paint_bar(image: np.ndarray, roi: Roi, ratio: float, fill: tuple[int, int, int] = HP_FILL) -> None:
    """按 ``ratio``（0~1）画一条填充条；未填充部分用暗色，避免被 HSV 判为有效列。"""
    ratio = min(1.0, max(0.0, float(ratio)))
    inner_x = roi.x + roi.inset
    inner_y = roi.y + roi.inset
    inner_w = roi.w - 2 * roi.inset
    inner_h = roi.h - 2 * roi.inset
    paint_rect(image, inner_x, inner_y, inner_w, inner_h, BAR_EMPTY)
    filled = int(round(inner_w * ratio))
    if filled > 0:
        paint_rect(image, inner_x, inner_y, filled, inner_h, fill)


def paint_nametag(image: np.ndarray, center: tuple[int, int] = (640, 385), width: int = 64, height: int = 12) -> None:
    """画一条"名字标签"（亮横条，宽高比 ≥ 2.5，高度落在 8~20 之间）。"""
    paint_rect(image, int(center[0]) - width // 2, int(center[1]) - height // 2, width, height, TEXT_FILL)


def paint_minimap(
    image: np.ndarray,
    calib: Calib,
    *,
    offset: tuple[int, int] = (0, 0),
    dots: Iterable[tuple[int, int]] = ((60, 40),),
    seed: int = 7,
) -> None:
    """画小地图：1px 白框 + 噪声内区（按 ``offset`` 平移）+ 若干黄点。"""
    roi = calib.roi.minimap
    x0, y0, x1, y1 = roi.x, roi.y, roi.x + roi.w, roi.y + roi.h
    inner_w = max(1, roi.w - 2)
    inner_h = max(1, roi.h - 2)
    inner = noise_background(inner_w, inner_h, seed=seed)
    inner = shift_image(inner, offset[0], offset[1])
    image[y0 + 1 : y1 - 1, x0 + 1 : x1 - 1] = inner
    # 白框：四条边各 1px
    image[y0, x0:x1] = BORDER_FILL
    image[y1 - 1, x0:x1] = BORDER_FILL
    image[y0:y1, x0] = BORDER_FILL
    image[y0:y1, x1 - 1] = BORDER_FILL
    for dot_x, dot_y in dots:
        paint_rect(image, x0 + 1 + int(dot_x), y0 + 1 + int(dot_y), 4, 4, DOT_FILL)


def make_frame(
    image: np.ndarray,
    *,
    captured_at: float,
    frame_seq: int = 0,
    content_seq: int | None = None,
    generation: int = 1,
    stale: bool = False,
    black_suspect: bool = False,
    stride: int = 0,
    dpi_scale: float = 1.0,
    backend: str = "synthetic",
) -> SyntheticFrame:
    """把 BGR/BGRA 图像打包成 ``FrameLike``（BGRA8，可指定 padding stride）。"""
    img = np.asarray(image)
    if img.dtype != np.uint8:
        raise ValueError(f"合成帧只接受 uint8，实际 {img.dtype}")
    if img.ndim != 3 or img.shape[2] not in (3, 4):
        raise ValueError(f"合成帧需要 (h,w,3|4) 图像，实际 {img.shape}")
    height, width = img.shape[0], img.shape[1]
    row_bytes = width * 4
    stride = int(stride) if stride else row_bytes
    if stride < row_bytes:
        raise ValueError(f"stride({stride}) 不得小于 width*4({row_bytes})")
    raw = np.zeros((height, stride), dtype=np.uint8)
    bgra = raw[:, :row_bytes].reshape(height, width, 4)
    bgra[:, :, :3] = img[:, :, :3]
    bgra[:, :, 3] = 255
    seq = int(frame_seq if content_seq is None else content_seq)
    return SyntheticFrame(
        buf=memoryview(raw.reshape(-1)),
        width=width,
        height=height,
        stride=stride,
        fmt="BGRA8",
        content_seq=seq,
        generation=int(generation),
        stale=bool(stale),
        black_suspect=bool(black_suspect),
        frame_seq=int(frame_seq),
        captured_at=float(captured_at),
        client_rect=(0, 0, width, height),
        dpi_scale=float(dpi_scale),
        backend=backend,
    )


def build_scene(
    calib: Calib,
    *,
    captured_at: float = 0.0,
    frame_seq: int = 0,
    content_seq: int | None = None,
    generation: int = 1,
    stale: bool = False,
    black_suspect: bool = False,
    hp: float = 0.62,
    mp: float = 0.9,
    minimap_offset: tuple[int, int] = (0, 0),
    dots: Sequence[tuple[int, int]] = ((60, 40),),
    nametag: bool = True,
    seed: int = 7,
) -> SyntheticFrame:
    """按标定画一帧"看起来正常"的游戏画面（CI 直接用这个驱动 hub）。"""
    width = calib.capture.client_w
    height = calib.capture.client_h
    image = blank_scene(width, height)
    paint_bar(image, calib.roi.hp_bar, hp, HP_FILL)
    paint_bar(image, calib.roi.mp_bar, mp, MP_FILL)
    paint_minimap(image, calib, offset=minimap_offset, dots=dots, seed=seed)
    if nametag:
        # 画在标定 ROI 正中：跟着标定走，改 ROI 不必同步改测试期望
        tag_roi = calib.roi.name_tag
        paint_nametag(image, center=(tag_roi.x + tag_roi.w // 2, tag_roi.y + tag_roi.h // 2))
    return make_frame(
        image,
        captured_at=captured_at,
        frame_seq=frame_seq,
        content_seq=content_seq,
        generation=generation,
        stale=stale,
        black_suspect=black_suspect,
    )
