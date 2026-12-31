"""血蓝条读取：HSV 区间 → 一维投影 → 填充比例（不做数字 OCR）。

判空铁律（设计 §3.2 / §5.1）：
- 有效列太少 → ``TOO_FEW_PIXELS``（遮挡 / UI 隐藏 / 分辨率不匹配）；
- 填充段断裂过多 → ``BROKEN_FILL``（技能特效覆盖）；
- 比例接近 0：**不猜 0.0**，必须连续 N 帧为 0 且异常哨兵给出死亡证据，才输出 0.0；
  否则 ``AMBIGUOUS_EMPTY``（"血量归零"与"读不到"在视觉上同构）。
"""

from __future__ import annotations

import math

import cv2
import numpy as np

from perception.calib.loader import BarHsv, Roi
from perception.frame import BgrScratch, resolve_roi
from perception.snapshot import Ratio, Reason

#: 判定"接近 0"的比例门限：低于它必须先走 0 值歧义确认流程。
_NEAR_ZERO_RATIO = 0.01
#: 允许的最大填充段数：1 段是正常填充，2 段容忍抗锯齿/描边断裂，≥3 段视为异常。
_MAX_SEGMENTS = 2
#: 有效列数下限的绝对部分（再少就没有统计意义）。
_MIN_VALID_COLUMNS = 3


class BarReader:
    """单条血/蓝条读取器；有状态（0 值连续帧计数），``reset()`` 清空。"""

    __slots__ = ("_cfg", "_roi", "_bgr", "_zero_run")

    def __init__(self, cfg: BarHsv, roi: Roi) -> None:
        self._cfg = cfg
        self._roi = roi
        self._bgr = BgrScratch()
        self._zero_run = 0

    def reset(self) -> None:
        """分辨率/DPI/后端重建时清缓存（0 值计数也必须清零，否则会跨代误判）。"""
        self._bgr.reset()
        self._zero_run = 0

    def read(
        self, view: np.ndarray, *, death_evidence: bool = False
    ) -> tuple[Ratio | None, Reason | None]:
        """读取一帧的填充比例；``view`` 为 ``(h, w, 4)`` 的 BGRA8 零拷贝视图。"""
        box, reason = resolve_roi(self._roi, view.shape[1], view.shape[0])
        if box is None:
            return None, reason
        if box.clipped:
            # 比例基准来自标定宽度，被裁切后分母失效——宁可判空
            return None, Reason.ROI_CLIPPED

        bgr = self._bgr.grab(view, box)
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        mask = np.zeros(bgr.shape[:2], dtype=np.uint8)
        for rng in self._cfg.ranges:
            mask |= cv2.inRange(hsv, np.array(rng.lo, dtype=np.uint8), np.array(rng.hi, dtype=np.uint8))

        fill_dir = self._roi.fill_dir
        if fill_dir in ("ltr", "rtl"):
            profile = mask.mean(axis=0, dtype=np.float32) / 255.0
        else:  # ttb / btb：纵向填充，投影到行
            profile = mask.mean(axis=1, dtype=np.float32) / 255.0
        total = profile.size
        valid = profile >= self._cfg.min_col_ratio
        valid_count = int(valid.sum())
        min_columns = max(_MIN_VALID_COLUMNS, int(math.ceil(self._cfg.min_occupancy * total)))
        if valid_count == 0:
            # 一个有效像素都没有：可能是血量真的归零，也可能是血条被隐藏/分辨率不匹配，
            # 视觉上同构 → 必须走 0 值歧义确认，绝不直接给 0.0
            return self._empty_result(death_evidence)
        if valid_count < min_columns:
            self._zero_run = 0
            return None, Reason.TOO_FEW_PIXELS

        indices = np.flatnonzero(valid)
        segments = 1 + int(np.count_nonzero(np.diff(indices) > 1))
        if segments > _MAX_SEGMENTS:
            self._zero_run = 0
            return None, Reason.BROKEN_FILL

        first = int(indices[0])
        last = int(indices[-1])
        if fill_dir in ("ltr", "ttb"):
            ratio = (last + 1) / total
        else:  # rtl / btb：从右/下端起算
            ratio = (total - first) / total
        ratio = min(1.0, max(0.0, ratio))

        if ratio < _NEAR_ZERO_RATIO:
            return self._empty_result(death_evidence)
        self._zero_run = 0
        return Ratio(ratio, None, False), None

    def _empty_result(self, death_evidence: bool) -> tuple[Ratio | None, Reason | None]:
        """0 值歧义确认：连续 N 帧为 0 **且** 死亡证据成立，才允许输出 0.0。"""
        self._zero_run += 1
        if self._zero_run >= self._cfg.empty_confirm_frames and death_evidence:
            return Ratio(0.0, None, False), None
        return None, Reason.AMBIGUOUS_EMPTY
