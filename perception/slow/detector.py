"""YOLO 怪物检测器（M1 只留接口 + 占位实现，本轮不训练、不加载模型）。

边界（务必守住）：
1. perception **只给屏幕事实**：``MobEntity.x/y``（世界坐标）在本模块里恒为 ``None``，
   世界坐标换算归 world_model；平台归属同理（``platform_id`` 由 world_model 填，这里留 -1）。
2. 未就绪时返回 ``(None, Reason)``，绝不返回"0 个检测框"——``()`` 是"看了没有"，
   ``None`` 才是"没看到"。
"""

from __future__ import annotations

import numpy as np

from core.contracts import MobEntity
from perception.calib.loader import Calib
from perception.slow.backend import InferBackend, create_backend
from perception.snapshot import MobDetection, MobView, Reason


def build_mob_entity(*, mob_id: int, cls: str, conf: float, detected_at: float) -> MobEntity:
    """构造感知侧的 ``MobEntity``：世界坐标与平台归属一律留空。

    ``x/y=None`` 是刻意的：世界坐标唯一写入方是 world_model（需要相机模型 + 平台归属），
    感知若自己换算就没人能定位误差来源。屏幕事实（``bbox`` / ``anchor_px``）走
    ``MobDetection``，与 ``mob_id`` 一一对应地挂在 ``MobView.detections`` 上。
    ``platform_id=-1`` 表示未定，按 T7 由 world_model 填。
    """
    return MobEntity(
        mob_id=int(mob_id),
        x=None,
        y=None,
        platform_id=-1,
        cls=str(cls),
        conf=float(conf),
        detected_at=float(detected_at),
    )


def build_mob_detection(
    *, mob_id: int, cls: str, conf: float, bbox: tuple[float, float, float, float], track_id: int = -1
) -> MobDetection:
    """构造屏幕事实：``anchor_px`` 固定取脚点 ``(cx, y2)``，不让下游各推一套。"""
    x1, y1, x2, y2 = (float(v) for v in bbox)
    return MobDetection(
        mob_id=int(mob_id),
        cls=str(cls),
        conf=float(conf),
        bbox=(x1, y1, x2, y2),
        anchor_px=((x1 + x2) / 2.0, y2),
        track_id=int(track_id),
    )


class MobDetector:
    """检测器外壳：后端未就绪时所有调用都快速返回，不碰像素。"""

    __slots__ = ("_calib", "_backend")

    def __init__(self, calib: Calib, backend: InferBackend | None = None) -> None:
        self._calib = calib
        self._backend = backend if backend is not None else create_backend(calib.model)

    @property
    def ready(self) -> bool:
        """后端是否可用（M1 恒为 False）。"""
        return bool(getattr(self._backend, "ready", False))

    @property
    def backend_name(self) -> str:
        return str(getattr(self._backend, "name", "none"))

    @property
    def reason(self) -> Reason:
        """当前不可用原因。"""
        return getattr(self._backend, "reason", None) or Reason.NOT_CALIBRATED

    def detect(self, view: np.ndarray, *, source_seq: int, captured_at: float, now: float):
        """返回 ``(MobView|None, Reason|None)``。

        M1 占位：不做 letterbox、不推理、不后处理，直接把"未就绪"如实上报。
        M3 落地时的顺序固定为：letterbox 到 ``model.input_size`` → ``backend.infer`` →
        置信度过滤 → NMS → UI 掩膜剔除 → 反变换回客户区像素 → 组装 ``MobEntity``。
        """
        del view, source_seq, captured_at, now  # 占位实现不消费输入
        if not self.ready:
            return None, self.reason
        return None, Reason.BACKEND_ERROR  # pragma: no cover - M3 才会走到这里
