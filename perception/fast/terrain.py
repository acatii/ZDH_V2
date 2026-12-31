"""静态地形配准：小地图不可用时，用**离线预烘焙**的梯度底图反推相机候选。

运行期**不读游戏文件**：底图是离线产物（``assets/terrain/<map_id>/``，由 consolidator/离线
脚本产出），本模块只做"梯度 + 相位相关"。

为什么必须有先验：全局搜索底图的代价在集显笔记本上完全不可接受（远超 1.2ms 预算），
因此本模块只做**局部精配准**——由 world_model 给 ``cam_hint``，我们只负责在 ±search_radius
内纠正误差。拿不到先验就判空（``LOW_CONF``），绝不瞎搜。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from perception.calib.loader import Calib
from perception.fast.phase import phase_shift_psr
from perception.snapshot import CameraState, Reason


@dataclass(frozen=True, slots=True)
class TerrainPlate:
    """一块地形的梯度底图及其坐标元数据。"""

    map_id: int
    gray: np.ndarray
    px_per_unit: float
    origin: tuple[int, int]
    valid_rects: tuple[tuple[int, int, int, int], ...]


def gradient_magnitude(gray: np.ndarray) -> np.ndarray:
    """Sobel 梯度幅值（uint8）：抗明暗变化，也不受小动画的绝对亮度影响。"""
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    magnitude = cv2.magnitude(gx, gy)
    return np.clip(magnitude, 0.0, 255.0).astype(np.uint8)


class TerrainReader:
    """地形配准读取器：底图懒加载 + 连续失败冷却，避免"无底图"时白烧 CPU。"""

    __slots__ = (
        "_calib",
        "_cfg",
        "_th",
        "_root",
        "_plate",
        "_load_reason",
        "_fail",
        "_last_try",
    )

    def __init__(self, calib: Calib, *, root: str | Path | None = None) -> None:
        self._calib = calib
        self._cfg = calib.terrain
        self._th = calib.thresholds
        self._root = Path(root) if root is not None else Path(__file__).resolve().parents[2]
        self._plate: TerrainPlate | None = None
        self._load_reason: Reason | None = None
        self._fail = 0
        self._last_try: float | None = None

    def reset(self) -> None:
        """清运行期计数；底图本身不重载（它不随分辨率/代数变化）。"""
        self._fail = 0
        self._last_try = None

    # ------------------------------------------------------------------ 底图加载

    def load(self) -> Reason | None:
        """懒加载底图与元数据；成功返回 ``None``。"""
        if self._plate is not None:
            return None
        if self._load_reason is not None:
            return self._load_reason
        plate_path = self._root / self._cfg.plate
        meta_path = self._root / self._cfg.meta
        if not plate_path.is_file() or not meta_path.is_file():
            self._load_reason = Reason.MISSING_TERRAIN
            return self._load_reason
        image = cv2.imread(str(plate_path), cv2.IMREAD_GRAYSCALE)
        if image is None:
            self._load_reason = Reason.MISSING_TERRAIN
            return self._load_reason
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._load_reason = Reason.MISSING_TERRAIN
            return self._load_reason
        expected = (int(image.shape[1]), int(image.shape[0]))
        plate_size = meta.get("plate_size")
        if not isinstance(plate_size, (list, tuple)) or len(plate_size) != 2:
            self._load_reason = Reason.MISSING_TERRAIN
            return self._load_reason
        if (int(plate_size[0]), int(plate_size[1])) != expected:
            self._load_reason = Reason.MISSING_TERRAIN
            return self._load_reason
        origin = meta.get("origin") or (0, 0)
        valid_rects = tuple(
            (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
            for r in meta.get("valid_rects", [])
            if isinstance(r, (list, tuple)) and len(r) == 4
        )
        self._plate = TerrainPlate(
            map_id=int(meta.get("map_id", self._cfg.map_id)),
            gray=image,
            px_per_unit=float(meta.get("px_per_unit", self._cfg.px_per_unit)),
            origin=(int(origin[0]), int(origin[1])),
            valid_rects=valid_rects,
        )
        return None

    # ------------------------------------------------------------------ 配准

    def read(
        self, view: np.ndarray, *, cam_hint: tuple[float, float] | None, now: float
    ) -> tuple[CameraState | None, Reason | None]:
        """局部精配准；``cam_hint`` 为世界坐标先验（缺先验直接判空）。"""
        reason = self.load()
        if reason is not None:
            return None, reason
        if cam_hint is None:
            return None, Reason.LOW_CONF
        if self._plate is None:  # pragma: no cover - load() 成功时必然非空
            return None, Reason.MISSING_TERRAIN
        if (
            self._fail >= self._th.terrain_max_fail_frames
            and self._last_try is not None
            and (now - self._last_try) * 1000.0 < self._th.terrain_retry_ms
        ):
            return None, Reason.DISABLED
        self._last_try = now

        height, width = view.shape[0], view.shape[1]
        patch_w = min(self._th.terrain_patch_w, width)
        patch_h = min(self._th.terrain_patch_h, height)
        screen_x0 = (width - patch_w) // 2
        screen_y0 = (height - patch_h) // 2
        screen_patch = np.ascontiguousarray(view[screen_y0 : screen_y0 + patch_h, screen_x0 : screen_x0 + patch_w, :3])
        screen_gray = cv2.cvtColor(screen_patch, cv2.COLOR_BGR2GRAY)
        current = gradient_magnitude(screen_gray)

        scale = self._plate.px_per_unit
        plate_x0 = int(round((cam_hint[0] + screen_x0 - self._plate.origin[0]) * scale))
        plate_y0 = int(round((cam_hint[1] + screen_y0 - self._plate.origin[1]) * scale))
        plate = self._plate.gray
        if (
            plate_x0 < 0
            or plate_y0 < 0
            or plate_x0 + patch_w > plate.shape[1]
            or plate_y0 + patch_h > plate.shape[0]
        ):
            return None, Reason.LOW_CONF
        reference = np.ascontiguousarray(plate[plate_y0 : plate_y0 + patch_h, plate_x0 : plate_x0 + patch_w])

        radius = self._cfg.search_radius
        shift_x, shift_y, psr = phase_shift_psr(current, reference, max_shift=(radius, radius))
        if psr < self._th.terrain_psr_min:
            self._fail += 1
            return None, Reason.LOW_PSR
        self._fail = 0
        # 内容右移 d ⇒ 相机左移 d/scale（与最小地图同一约定）
        cam = (
            float(cam_hint[0]) - shift_x / scale,
            float(cam_hint[1]) - shift_y / scale,
        )
        conf = min(1.0, psr / (2.0 * self._th.terrain_psr_min))
        return CameraState(x=cam[0], y=cam[1], conf=conf, source="terrain"), None
