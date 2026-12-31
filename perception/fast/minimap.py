"""小地图：白框定位（缓存）→ 黄点提取（每帧）→ 背景差分 + 相位相关求滚动量。

三层各自独立失败、独立判空（设计 §3.3）：
- L1 白框：只在超时 / 分辨率变化 / 连续无黄点时重定位，结果缓存；
- L2 黄点：每帧全量提取，坐标一律换算成**客户区像素**；
- L3 滚动：维护 EMA 背景 `B`，用相位相关求位移（PSR 不足即不更新 `cam`，不回填旧值）。

`cam` 是**相对累积**量（本模块只给候选，是否采信由 world_model 决定）：
内容右移 dx 像素 ⇒ 相机左移 dx/scale，因此 `cam -= (dx, dy) / px_per_unit`。
"""

from __future__ import annotations

import cv2
import numpy as np

from perception.calib.loader import Calib
from perception.fast.phase import hanning_window, phase_shift_psr
from perception.frame import BgrScratch, RoiBox, resolve_roi
from perception.snapshot import CameraState, MinimapDot, MinimapState, Reason

#: 白框内区的宽高比允许范围（设计 §3.3 给定，不属于标定数值）
_MIN_ASPECT = 0.8
_MAX_ASPECT = 2.5


class MinimapReader:
    """小地图读取器；持有白框缓存与背景参考图，``reset()`` 时全部清空。"""

    __slots__ = (
        "_calib",
        "_roi",
        "_th",
        "_bgr",
        "_inner",
        "_inner_at",
        "_prev",
        "_cam",
        "_align_fail",
        "_dotless",
        "_window",
        "_window_shape",
    )

    def __init__(self, calib: Calib) -> None:
        self._calib = calib
        self._roi = calib.roi.minimap
        self._th = calib.thresholds
        self._bgr = BgrScratch()
        self._inner: tuple[int, int, int, int] | None = None
        self._inner_at: float | None = None
        self._prev: np.ndarray | None = None
        self._cam: tuple[float, float] | None = None
        self._align_fail = 0
        self._dotless = 0
        self._window: np.ndarray | None = None
        self._window_shape: tuple[int, int] | None = None

    def reset(self) -> None:
        """后端重建 / 分辨率 / DPI 变化时清缓存：旧坐标系下的一切都不可信。"""
        self._bgr.reset()
        self._inner = None
        self._inner_at = None
        self._prev = None
        self._cam = None
        self._align_fail = 0
        self._dotless = 0

    # ------------------------------------------------------------------ 对外入口

    def read(
        self, view: np.ndarray, *, now: float
    ) -> tuple[MinimapState | None, CameraState | None, Reason | None]:
        """返回 ``(小地图状态, 相机候选, 判空原因)``。

        ``reason`` 描述本次**被判空的那一项**：小地图整体不可用时描述小地图，
        小地图可用但求不出滚动量时描述 ``cam``；两者都有值时 ``reason=None``。
        """
        box, reason = resolve_roi(self._roi, view.shape[1], view.shape[0])
        if box is None:
            return None, None, reason
        if box.clipped:
            return None, None, Reason.ROI_CLIPPED

        inner = self._resolve_inner(view, box, now)
        if inner is None:
            return None, None, Reason.LOW_CONF
        x0, y0, x1, y1 = inner

        # 内区只做一次拷贝（≤ 64KB），后续黄点与灰度都在这个连续缓冲上做
        region = self._bgr.grab(view, RoiBox(x0, y0, x1, y1))
        dots = self._read_dots(region, x0, y0)
        if not dots:
            self._dotless += 1
            if self._dotless >= self._th.minimap_max_dotless_frames:
                # 长期零黄点：白框缓存大概已经过期，强制下次重定位
                self._inner = None
                self._dotless = 0
        else:
            self._dotless = 0

        if self._calib.minimap.mode == "static_map":
            # 小地图不滚动：本帧只能给标记点，"自身在哪"需要标记类型映射（素材缺口）
            state = MinimapState(inner_rect=inner, dots=dots, source="static_map", conf=0.0)
            return state, None, Reason.LOW_CONF

        cam, conf, reason = self._update_scroll(region)
        if reason is Reason.LOW_PSR and self._align_fail >= self._th.minimap_max_align_fail_frames:
            return None, None, Reason.LOW_PSR
        state = MinimapState(inner_rect=inner, dots=dots, source="scrolling", conf=conf)
        return state, cam, reason

    # ------------------------------------------------------------------ L1 白框

    def _resolve_inner(self, view: np.ndarray, box, now: float) -> tuple[int, int, int, int] | None:
        """缓存优先：超时或缓存缺失时才重定位白框。"""
        if self._roi.border.mode == "manual":
            # 固定 UI（WingsMS 私服）：标定 ROI 就是小地图**内容区**，不做白框搜索。
            # 为什么必须这么配：该面板的白色边框属于"窗口外框"，把整面板当 ROI 搜索时
            # 上方的标题栏（mini map / 缩放 / WORLD 按钮）会被并进内区，静态标题栏占 18% 高度，
            # 相位相关会把它当"没动"，滚动的 cam 估计系统性偏小（实测约 20%）。
            return (box.x0, box.y0, box.x1, box.y1)
        stale = self._inner is None or self._inner_at is None
        if not stale:
            assert self._inner_at is not None
            stale = (now - self._inner_at) * 1000.0 > self._th.minimap_relocalize_ms
        if not stale:
            return self._inner
        located = self._locate_border(view, box)
        if located is not None:
            self._inner = located
            self._inner_at = now
            self._prev = None  # 内区变了，上一帧参考图作废
            return located
        return self._inner  # 定位失败退回缓存；没有缓存就返回 None

    def _locate_border(self, view: np.ndarray, box) -> tuple[int, int, int, int] | None:
        """在粗 ROI 内用近白像素的行/列投影找白框四条边。"""
        region = view[box.y0 : box.y1, box.x0 : box.x1, :3]
        hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
        border = self._calib.hsv.minimap_border
        white = cv2.inRange(
            hsv,
            np.array((0, 0, border.v_min), dtype=np.uint8),
            np.array((180, border.s_max, 255), dtype=np.uint8),
        )
        col_ratio = white.mean(axis=0, dtype=np.float32) / 255.0
        row_ratio = white.mean(axis=1, dtype=np.float32) / 255.0
        thr = self._th.minimap_border_white_ratio
        cols = np.flatnonzero(col_ratio >= thr)
        rows = np.flatnonzero(row_ratio >= thr)
        if cols.size < 2 or rows.size < 2:
            return None
        left, right = int(cols[0]), int(cols[-1])
        top, bottom = int(rows[0]), int(rows[-1])
        width = right - left
        height = bottom - top
        if width < 8 or height < 8:
            return None
        tol = self._roi.border.tol or self._th.minimap_border_max_offset
        if abs(width - self._roi.w) > tol or abs(height - self._roi.h) > tol:
            return None
        aspect = width / height
        if not (_MIN_ASPECT <= aspect <= _MAX_ASPECT):
            return None
        edges = (
            white[top, left : right + 1],
            white[bottom, left : right + 1],
            white[top : bottom + 1, left],
            white[top : bottom + 1, right],
        )
        closure = min(float(edge.mean()) / 255.0 for edge in edges)
        if closure < self._th.minimap_border_close_ratio:
            return None
        return (box.x0 + left + 1, box.y0 + top + 1, box.x0 + right, box.y0 + bottom)

    # ------------------------------------------------------------------ L2 黄点

    def _read_dots(self, region: np.ndarray, offset_x: int, offset_y: int) -> tuple[MinimapDot, ...]:
        hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
        cfg = self._calib.hsv.minimap_dot
        mask = np.zeros(region.shape[:2], dtype=np.uint8)
        for rng in cfg.ranges:
            mask |= cv2.inRange(hsv, np.array(rng.lo, dtype=np.uint8), np.array(rng.hi, dtype=np.uint8))
        count, _labels, stats, centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
        dots: list[MinimapDot] = []
        for index in range(1, count):
            area = int(stats[index, cv2.CC_STAT_AREA])
            if area < cfg.area_min or area > cfg.area_max:
                continue
            cx, cy = centroids[index]
            # 标记类型（自身/怪物/传送门）需要真实截图建立颜色映射，本版一律 unknown
            dots.append(
                MinimapDot(x=float(cx) + offset_x, y=float(cy) + offset_y, kind="unknown", area=area)
            )
        return tuple(dots)

    # ------------------------------------------------------------------ L3 滚动

    def _update_scroll(self, region: np.ndarray) -> tuple[CameraState | None, float, Reason | None]:
        """用**相邻两帧**做相位相关求滚动量。

        为什么不用 EMA 背景参考图：滚动时整幅小地图都在动，EMA 参考图会滞后（alpha=0.05
        时每帧只吸收 5%），把"累积位移"当成"本帧位移"，滚得越快偏差越大。相邻帧相关没有
        滞后问题；EMA 背景留给"区分静态图标/动态标记"，那需要真实素材才能定标，本版未接入。
        """
        gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
        if self._prev is None or self._prev.shape != gray.shape:
            self._prev = gray.astype(np.float32)
            self._align_fail = 0
            return None, 0.0, Reason.LOW_CONF  # 首帧只能建参考，不给位移

        ds_w = min(self._th.minimap_downsample_w, gray.shape[1] - 1)
        ds_h = min(self._th.minimap_downsample_h, gray.shape[0] - 1)
        cur = cv2.resize(gray, (ds_w, ds_h), interpolation=cv2.INTER_AREA).astype(np.float32)
        ref = cv2.resize(self._prev, (ds_w, ds_h), interpolation=cv2.INTER_AREA)
        self._prev = gray.astype(np.float32)
        if self._window is None or self._window_shape != (ds_h, ds_w):
            self._window = hanning_window(ds_h, ds_w)
            self._window_shape = (ds_h, ds_w)

        scale_x = gray.shape[1] / ds_w
        scale_y = gray.shape[0] / ds_h
        radius = self._th.minimap_search_radius
        limit_x = max(1, int(round(radius / scale_x)))
        limit_y = max(1, int(round(radius / scale_y)))
        shift_x, shift_y, psr = phase_shift_psr(
            cur, ref, window=self._window, max_shift=(limit_x, limit_y)
        )

        if psr < self._th.minimap_psr_min:
            self._align_fail += 1
            return None, 0.0, Reason.LOW_PSR
        self._align_fail = 0
        move_x = shift_x * scale_x / self._calib.minimap.px_per_unit
        move_y = shift_y * scale_y / self._calib.minimap.px_per_unit
        base_x, base_y = self._cam if self._cam is not None else (0.0, 0.0)
        self._cam = (base_x - move_x, base_y - move_y)
        conf = min(1.0, psr / (2.0 * self._th.minimap_psr_min))
        return CameraState(x=self._cam[0], y=self._cam[1], conf=conf, source="minimap"), conf, None
