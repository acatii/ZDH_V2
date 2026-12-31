"""玩家名字标签：用"笔画密度"定位，不做 OCR。

输出只回答"自身名字标签在哪"（供小地图自机点互校 / 死亡判定 / 地形配准先验），
找不到就返回 ``None``——**绝不返回上次位置**（设计 §3.4）。
"""

from __future__ import annotations

import cv2
import numpy as np

from perception.calib.loader import Calib
from perception.frame import BgrScratch, resolve_roi
from perception.snapshot import NameTagState, Reason


class NameTagReader:
    """名字标签读取器（无跨帧状态，``reset()`` 仅为接口一致）。"""

    __slots__ = ("_calib", "_roi", "_th", "_bgr")

    def __init__(self, calib: Calib) -> None:
        self._calib = calib
        self._roi = calib.roi.name_tag
        self._th = calib.thresholds
        self._bgr = BgrScratch()

    def reset(self) -> None:
        self._bgr.reset()

    def read(self, view: np.ndarray) -> tuple[NameTagState | None, Reason | None]:
        box, reason = resolve_roi(self._roi, view.shape[1], view.shape[0])
        if box is None:
            return None, reason
        if box.clipped:
            return None, Reason.ROI_CLIPPED
        region = self._bgr.grab(view, box)
        hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
        cfg = self._calib.hsv.name_tag
        # 浅色字 + 深色描边：亮且低饱和
        mask = cv2.inRange(
            hsv,
            np.array((0, 0, cfg.v_min), dtype=np.uint8),
            np.array((180, cfg.s_max, 255), dtype=np.uint8),
        )
        # 水平闭运算把同一行的字符连成一条，避免逐字误判
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 1))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)

        count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
        height, width = mask.shape
        center_x = width / 2.0
        center_y = height / 2.0
        third_x = width / 6.0
        third_y = height / 6.0
        best: tuple[tuple[float, ...], tuple[int, int, int, int]] | None = None
        for index in range(1, count):
            x = int(stats[index, cv2.CC_STAT_LEFT])
            y = int(stats[index, cv2.CC_STAT_TOP])
            w = int(stats[index, cv2.CC_STAT_WIDTH])
            h = int(stats[index, cv2.CC_STAT_HEIGHT])
            if h < cfg.row_h_min or h > cfg.row_h_max:
                continue
            if w / h < self._th.nametag_min_row_aspect:
                continue
            cx = x + w / 2.0
            cy = y + h / 2.0
            in_center = abs(cx - center_x) <= third_x and abs(cy - center_y) <= third_y
            distance = ((cx - center_x) ** 2 + (cy - center_y) ** 2) ** 0.5
            # 优先级：中心区优先 > 距中心更近 > 行更宽（更可能是完整名字）
            key = (0.0 if in_center or not self._calib.roi.name_tag.center_priority else 1.0, distance, -float(w))
            if best is None or key < best[0]:
                best = (key, (x, y, x + w, y + h))
        if best is None:
            return None, Reason.TOO_FEW_PIXELS
        x0, y0, x1, y1 = best[1]
        bbox = (float(x0 + box.x0), float(y0 + box.y0), float(x1 + box.x0), float(y1 + box.y0))
        center = ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)
        # 未提供字符模板集，无法给出可靠相似度——按契约允许 conf=None，不编造数字
        return NameTagState(bbox=bbox, center=center, conf=None), None
