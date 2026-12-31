"""UI 干扰区掩膜：在后处理阶段剔除"框在 UI 上"的假检测（不做整帧涂黑裁剪）。

为什么只做剔除：整帧裁剪会白白浪费算力，而且 UI 区常常是"怪物被挡住"而不是"没有怪"，
剔除后由上游判空语义处理更诚实（设计 §4.2）。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

import numpy as np


def build_ui_mask(items: Iterable[Any], width: int, height: int) -> np.ndarray:
    """把标定 ``ui_mask[]`` 生成为 ``(h, w)`` 的 0/1 掩膜（可重叠，取并集）。"""
    if width <= 0 or height <= 0:
        raise ValueError(f"非法掩膜尺寸: {width}x{height}")
    mask = np.zeros((height, width), dtype=np.uint8)
    for item in items:
        rect = getattr(item, "rect", item)
        x0 = max(0, int(rect.x))
        y0 = max(0, int(rect.y))
        x1 = min(width, int(rect.x) + int(rect.w))
        y1 = min(height, int(rect.y) + int(rect.h))
        if x1 > x0 and y1 > y0:
            mask[y0:y1, x0:x1] = 1
    return mask


def box_cover_ratio(box: Sequence[float], mask: np.ndarray) -> float:
    """检测框覆盖的掩膜像素占比（0~1）。"""
    x0, y0, x1, y1 = _clip_box(box, mask.shape[1], mask.shape[0])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    region = mask[y0:y1, x0:x1]
    return float(region.mean())


def center_in_mask(box: Sequence[float], mask: np.ndarray) -> bool:
    """检测框中心是否落在掩膜内。"""
    x0, y0, x1, y1 = _clip_box(box, mask.shape[1], mask.shape[0])
    if x1 <= x0 or y1 <= y0:
        return False
    cx = min(mask.shape[1] - 1, max(0, int((x0 + x1) // 2)))
    cy = min(mask.shape[0] - 1, max(0, int((y0 + y1) // 2)))
    return bool(mask[cy, cx])


def keep_box(box: Sequence[float], mask: np.ndarray, *, cover_max: float) -> bool:
    """综合剔除规则：中心在 UI 内，或 UI 覆盖超过 ``cover_max``，都判为假检测。"""
    if center_in_mask(box, mask):
        return False
    return box_cover_ratio(box, mask) <= cover_max


def filter_boxes(boxes: Iterable[Sequence[float]], mask: np.ndarray, *, cover_max: float) -> tuple:
    """过滤一批检测框，返回保留下来的元组（保序、确定性）。"""
    return tuple(box for box in boxes if keep_box(box, mask, cover_max=cover_max))


def _clip_box(box: Sequence[float], width: int, height: int) -> tuple[int, int, int, int]:
    if len(box) != 4:
        raise ValueError(f"bbox 必须是 (x1,y1,x2,y2)，实际 {box!r}")
    x0 = int(max(0, min(width, round(float(box[0])))))
    y0 = int(max(0, min(height, round(float(box[1])))))
    x1 = int(max(0, min(width, round(float(box[2])))))
    y1 = int(max(0, min(height, round(float(box[3])))))
    return x0, y0, x1, y1
