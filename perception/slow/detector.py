"""YOLO 怪物检测器：letterbox → 推理 → 解码 → NMS → 反变换 → UI 掩膜剔除。

边界（务必守住）：
1. perception **只给屏幕事实**：``MobEntity.x/y``（世界坐标）在本模块里恒为 ``None``，
   世界坐标换算归 world_model；平台归属同理（``platform_id`` 由 world_model 填，这里留 -1）。
2. 未就绪 / 推理失败 / 输出形状不认识 → 返回 ``(None, Reason)``，绝不返回"0 个检测框"
   ——``()`` 是"看了没有"，``None`` 才是"没看到"。
3. 坐标只在这一个函数里换算一次：模型输入像素 → 客户区像素，下游一律拿客户区 bbox。

后处理顺序固定（设计 §4.2）：置信度过滤 → NMS → 反 letterbox → 最小边长过滤 →
UI 掩膜剔除 → 组装。先 NMS 再反变换，省掉"在客户区坐标里重复做 NMS"的多余开销。
"""

from __future__ import annotations

import time
from pathlib import Path

import cv2
import numpy as np

from core.contracts import MobEntity
from perception.calib.loader import Calib, ModelCfg
from perception.slow.backend import InferBackend, create_backend
from perception.slow.ui_mask import build_ui_mask, keep_box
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
    """检测器外壳：后端未就绪时所有调用都快速返回，不碰像素。

    缓冲复用（设计 §2.3）：letterbox 画布与输入张量都在实例上预分配，尺寸/通道顺序变化
    才重建；``detect`` 返回后画布内容即被下一帧覆盖，**不得跨帧持有**。
    """

    __slots__ = ("_calib", "_backend", "_th", "_rect", "_mask", "_canvas", "_blob")

    def __init__(self, calib: Calib, backend: InferBackend | None = None, *, root: str | Path | None = None) -> None:
        self._calib = calib
        self._th = calib.thresholds
        self._rect = calib.roi.detect_rect
        self._backend = backend if backend is not None else create_backend(calib.model, root)
        self._mask: np.ndarray | None = None
        self._canvas: np.ndarray | None = None
        self._blob: np.ndarray | None = None

    @property
    def ready(self) -> bool:
        """后端是否可用（权重缺失 / 运行时缺失时为 False）。"""
        return bool(getattr(self._backend, "ready", False))

    @property
    def backend_name(self) -> str:
        return str(getattr(self._backend, "name", "none"))

    @property
    def reason(self) -> Reason:
        """当前不可用原因。"""
        return getattr(self._backend, "reason", None) or Reason.NOT_CALIBRATED

    # ------------------------------------------------------------------ 主链路

    def detect(self, view: np.ndarray, *, source_seq: int, captured_at: float, now: float):
        """返回 ``(MobView|None, Reason|None)``；``MobView.detections == ()`` 才是"看了没有"。"""
        if not self.ready:
            return None, self.reason
        cfg = self._calib.model
        height, width = view.shape[:2]
        x0 = max(0, int(self._rect.x))
        y0 = max(0, int(self._rect.y))
        x1 = min(width, int(self._rect.x) + int(self._rect.w))
        y1 = min(height, int(self._rect.y) + int(self._rect.h))
        if x1 - x0 < 1 or y1 - y0 < 1:
            return None, Reason.ROI_OUT_OF_BOUNDS

        crop = view[y0:y1, x0:x1, :3]  # BGRA → BGR 视图（零拷贝，cv2 直接消费带 stride 的切片）
        source_w, source_h = x1 - x0, y1 - y0
        scale, pad_x, pad_y = self._letterbox(crop, cfg, source_w, source_h)
        blob = self._to_blob(cfg)

        started = time.perf_counter()
        raw = self._backend.infer(blob)
        infer_ms = (time.perf_counter() - started) * 1000.0
        if raw is None:
            return None, Reason.BACKEND_ERROR

        decoded = self._decode(raw, cfg)
        if decoded is None:
            return None, Reason.BACKEND_ERROR
        boxes, scores, class_ids = decoded

        # 反 letterbox → 客户区像素（模型输入坐标 → 缩放还原 → 加 ROI 偏移）
        client = np.empty_like(boxes)
        client[:, 0] = (boxes[:, 0] - pad_x) / scale + x0
        client[:, 1] = (boxes[:, 1] - pad_y) / scale + y0
        client[:, 2] = (boxes[:, 2] - pad_x) / scale + x0
        client[:, 3] = (boxes[:, 3] - pad_y) / scale + y0

        mask = self._ui_mask(width, height)
        min_side = float(self._th.det_min_box_px)
        detections: list[MobDetection] = []
        mobs: list[MobEntity] = []
        for index in range(client.shape[0]):
            bx1, by1, bx2, by2 = (float(v) for v in client[index])
            bx1, bx2 = max(float(x0), bx1), min(float(x1), bx2)
            by1, by2 = max(float(y0), by1), min(float(y1), by2)
            if bx2 - bx1 < min_side or by2 - by1 < min_side:
                continue
            box = (bx1, by1, bx2, by2)
            if not keep_box(box, mask, cover_max=self._th.ui_mask_cover):
                continue  # 框落在血条/HUD 上：是 UI 不是怪
            conf = float(scores[index])
            cls = str(cfg.classes[int(class_ids[index])])
            mob_id = len(detections) + 1
            detections.append(build_mob_detection(mob_id=mob_id, cls=cls, conf=conf, bbox=box))
            mobs.append(build_mob_entity(mob_id=mob_id, cls=cls, conf=conf, detected_at=captured_at))

        return (
            MobView(
                mobs=tuple(mobs),
                detections=tuple(detections),
                source_seq=int(source_seq),
                source_captured_at=float(captured_at),
                produced_at=float(now),
                backend=self.backend_name,
                input_size=cfg.input_size,
                infer_ms=float(infer_ms),
            ),
            None,
        )

    # ------------------------------------------------------------------ 前处理

    def _letterbox(self, crop: np.ndarray, cfg: ModelCfg, source_w: int, source_h: int) -> tuple[float, int, int]:
        """等比缩放 + 居中填充到 ``input_size``；返回 ``(scale, pad_x, pad_y)``。"""
        in_w, in_h = cfg.input_size
        scale = min(in_w / source_w, in_h / source_h)
        new_w = max(1, int(round(source_w * scale)))
        new_h = max(1, int(round(source_h * scale)))
        pad_x = (in_w - new_w) // 2
        pad_y = (in_h - new_h) // 2
        canvas = self._canvas
        if canvas is None or canvas.shape[0] != in_h or canvas.shape[1] != in_w:
            canvas = np.empty((in_h, in_w, 3), dtype=np.uint8)
            self._canvas = canvas
        canvas[:, :] = int(cfg.pad_value)  # 填充色必须与训练时一致（默认 114 灰）
        canvas[pad_y : pad_y + new_h, pad_x : pad_x + new_w] = cv2.resize(
            crop, (new_w, new_h), interpolation=cv2.INTER_LINEAR
        )
        return scale, pad_x, pad_y

    def _to_blob(self, cfg: ModelCfg) -> np.ndarray:
        """HWC(uint8) → NCHW(float32)；归一化**不在图里**时必须自己做 ``/255``。"""
        canvas = self._canvas
        assert canvas is not None
        in_h, in_w = cfg.input_size[1], cfg.input_size[0]
        blob = self._blob
        if blob is None or blob.shape[2] != in_h or blob.shape[3] != in_w:
            blob = np.empty((1, 3, in_h, in_w), dtype=np.float32)
            self._blob = blob
        source = canvas if cfg.channel_order == "bgr" else canvas[:, :, ::-1]
        np.copyto(blob[0], np.moveaxis(source, 2, 0), casting="unsafe")
        if not cfg.normalize_in_graph:
            blob /= 255.0
        return blob

    # ------------------------------------------------------------------ 后处理

    def _decode(self, raw: np.ndarray, cfg: ModelCfg) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
        """把 YOLO 原始输出解成 ``(xyxy, score, class_id)``（仍在模型输入坐标系）。

        兼容三种常见导出：``(1, 4+nc, N)``、``(1, N, 4+nc)``、带 objectness 的
        ``(1, 5+nc, N)``。形状认不出就返回 ``None``（⇒ ``BACKEND_ERROR``），绝不硬解。
        """
        array = np.asarray(raw, dtype=np.float32)
        if array.ndim == 3:
            if array.shape[0] != 1:
                return None
            array = array[0]
        elif array.ndim != 2:
            return None
        nc = len(cfg.classes)
        layout = cfg.output_layout
        if layout == "auto":
            rows, cols = array.shape
            nc_major = rows in (4 + nc, 5 + nc)
            n_major = cols in (4 + nc, 5 + nc)
            if nc_major and not n_major:
                layout = "nc_major"
            elif n_major and not nc_major:
                layout = "n_major"
            else:  # 两侧都像/都不像：锚点数通常远多于通道数，按"长边是锚点"裁决
                layout = "nc_major" if rows <= cols else "n_major"
        if layout == "nc_major":
            array = array.T
        channels = array.shape[1]
        if channels == 4 + nc:
            boxes4 = array[:, :4]
            scores_all = array[:, 4:]
        elif channels == 5 + nc:
            boxes4 = array[:, :4]
            scores_all = array[:, 5:] * array[:, 4:5]  # objectness × 类别分
        else:
            return None
        if boxes4.shape[0] == 0:
            return (
                np.zeros((0, 4), dtype=np.float32),
                np.zeros((0,), dtype=np.float32),
                np.zeros((0,), dtype=np.int64),
            )
        class_ids = scores_all.argmax(axis=1).astype(np.int64)
        scores = scores_all[np.arange(scores_all.shape[0]), class_ids]
        keep = scores >= float(self._th.det_conf)
        boxes4 = boxes4[keep]
        scores = scores[keep]
        class_ids = class_ids[keep]
        if boxes4.shape[0] == 0:
            return boxes4, scores, class_ids
        # cx,cy,w,h → x1,y1,x2,y2
        half_w = boxes4[:, 2] / 2.0
        half_h = boxes4[:, 3] / 2.0
        xyxy = np.stack(
            (boxes4[:, 0] - half_w, boxes4[:, 1] - half_h, boxes4[:, 0] + half_w, boxes4[:, 1] + half_h),
            axis=1,
        )
        picked = nms_indices(xyxy, scores, float(self._th.nms_iou))
        return xyxy[picked], scores[picked], class_ids[picked]

    def _ui_mask(self, width: int, height: int) -> np.ndarray:
        """UI 掩膜（懒构建，尺寸变化才重建）。"""
        mask = self._mask
        if mask is None or mask.shape[0] != height or mask.shape[1] != width:
            mask = build_ui_mask(self._calib.ui_mask, width, height)
            self._mask = mask
        return mask


def nms_indices(boxes: np.ndarray, scores: np.ndarray, iou_thr: float) -> np.ndarray:
    """纯 numpy 贪心 NMS：按分数降序保留，返回**按下标升序**的保留索引（确定性）。"""
    if boxes.shape[0] == 0:
        return np.zeros((0,), dtype=np.int64)
    order = np.argsort(-scores, kind="stable")
    keep: list[int] = []
    while order.size:
        current = int(order[0])
        keep.append(current)
        if order.size == 1:
            break
        rest = order[1:]
        iou = _iou_one_to_many(boxes[current], boxes[rest])
        order = rest[iou <= iou_thr]
    return np.sort(np.asarray(keep, dtype=np.int64))


def _iou_one_to_many(box: np.ndarray, boxes: np.ndarray) -> np.ndarray:
    """单个框对一批框的 IoU。"""
    x1 = np.maximum(box[0], boxes[:, 0])
    y1 = np.maximum(box[1], boxes[:, 1])
    x2 = np.minimum(box[2], boxes[:, 2])
    y2 = np.minimum(box[3], boxes[:, 3])
    inter_w = np.clip(x2 - x1, 0.0, None)
    inter_h = np.clip(y2 - y1, 0.0, None)
    inter = inter_w * inter_h
    area_box = max(0.0, float(box[2] - box[0])) * max(0.0, float(box[3] - box[1]))
    area_rest = np.clip(boxes[:, 2] - boxes[:, 0], 0.0, None) * np.clip(boxes[:, 3] - boxes[:, 1], 0.0, None)
    union = area_box + area_rest - inter
    return np.where(union > 0.0, inter / np.maximum(union, 1e-9), 0.0)
