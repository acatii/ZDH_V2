"""慢线检测器链路测试：letterbox → 推理 → 解码 → NMS → 反变换 → UI 掩膜剔除。

为什么用"注入假后端"而不是真模型：CI 里既没有 ONNX 权重也没有 onnxruntime，
而这条链路的正确性（坐标换算、置信度过滤、NMS、UI 剔除）与权重精度无关。
假后端只负责吐出**与真实 YOLO 同形状**的张量，其余全部走生产代码。

坐标口径（默认标定：input 640×384、detect_rect 0,0,1280×720）：
``scale = min(640/1280, 384/720) = 0.5`` → letterbox 后 640×360，上下各 pad 12px，
``pad_x = 0``。因此 模型坐标 ``m`` → 客户区 ``c = (m - pad) / 0.5``。
"""

from __future__ import annotations

import dataclasses
import time
from types import SimpleNamespace

import numpy as np
import pytest

from perception.calib.loader import Calib, Rect, load_calib
from perception.frame import to_bgra_view
from perception.slow.backend import InferBackend, OnnxCpuBackend
from perception.slow.detector import MobDetector
from perception.slow.worker import SlowLane
from perception.snapshot import Reason
from perception.synth import blank_scene, build_scene, make_frame

#: 默认标定下 letterbox 的换算常数（写死在这里，避免测试跟着实现一起漂移）。
SCALE = 0.5
PAD_X = 0
PAD_Y = 12


@pytest.fixture(scope="module")
def calib() -> Calib:
    return load_calib()


class _FakeBackend:
    """假后端：返回预置输出张量，并记录收到的 blob（用于验证前处理）。"""

    ready = True
    reason = None
    name = "fake"

    def __init__(self, output) -> None:
        self.input_size = (640, 384)
        self._output = output
        self.blobs: list[np.ndarray] = []

    def infer(self, blob):
        self.blobs.append(np.array(blob, copy=True))
        return self._output


class _BrokenBackend:
    """推理失败的后端（模拟运行时出错）。"""

    ready = True
    reason = None
    name = "broken"
    input_size = (640, 384)

    def infer(self, blob):
        return None


def _yolo_output(boxes_xyxy, scores, *, layout: str = "nc_major", nc: int = 1, objectness: float | None = None):
    """把模型坐标的 xyxy 框打包成 YOLO 风格输出张量。

    ``layout="nc_major"`` → ``(1, 4+nc, N)``；``layout="n_major"`` → ``(1, N, 4+nc)``；
    给 ``objectness`` 则通道数变为 ``5+nc``（首列是 objectness）。
    """
    count = len(boxes_xyxy)
    channels = (5 if objectness is not None else 4) + nc
    table = np.zeros((count, channels), dtype=np.float32)
    for index, (x1, y1, x2, y2) in enumerate(boxes_xyxy):
        table[index, 0] = (x1 + x2) / 2.0
        table[index, 1] = (y1 + y2) / 2.0
        table[index, 2] = x2 - x1
        table[index, 3] = y2 - y1
        if objectness is not None:
            table[index, 4] = float(objectness)
            table[index, 5] = float(scores[index])
        else:
            table[index, 4] = float(scores[index])
    if layout == "nc_major":
        return table.T.reshape(1, channels, count)
    return table.reshape(1, count, channels)


def _scene_view(calib: Calib):
    return to_bgra_view(build_scene(calib, captured_at=1.0))


def _to_client(model_x: float, model_y: float) -> tuple[float, float]:
    """模型输入坐标 → 客户区像素（生产代码里的反变换口径）。"""
    return (model_x - PAD_X) / SCALE, (model_y - PAD_Y) / SCALE


def _to_model(client_x: float, client_y: float) -> tuple[float, float]:
    """客户区像素 → 模型输入坐标（用于构造"落在 UI 上"的假检测框）。"""
    return client_x * SCALE + PAD_X, client_y * SCALE + PAD_Y


# ---------------------------------------------------------------------- 坐标换算


def test_model_boxes_are_mapped_back_to_client_pixels(calib: Calib) -> None:
    backend = _FakeBackend(_yolo_output([(100.0, 100.0, 200.0, 200.0)], [0.9]))
    detector = MobDetector(calib, backend=backend)
    view, reason = detector.detect(_scene_view(calib), source_seq=7, captured_at=1.0, now=1.02)

    assert reason is None and view is not None
    assert len(view.detections) == 1
    detection = view.detections[0]
    expected_x1, expected_y1 = _to_client(100.0, 100.0)
    expected_x2, expected_y2 = _to_client(200.0, 200.0)
    assert detection.bbox[0] == pytest.approx(expected_x1, abs=0.01)
    assert detection.bbox[1] == pytest.approx(expected_y1, abs=0.01)
    assert detection.bbox[2] == pytest.approx(expected_x2, abs=0.01)
    assert detection.bbox[3] == pytest.approx(expected_y2, abs=0.01)
    # 脚点固定取 (cx, y2)；世界坐标/平台归属仍由 world_model 填
    assert detection.anchor_px[0] == pytest.approx((expected_x1 + expected_x2) / 2.0, abs=0.01)
    assert detection.anchor_px[1] == pytest.approx(expected_y2, abs=0.01)
    assert detection.platform_id == -1
    assert view.mobs[0].x is None and view.mobs[0].y is None
    assert view.source_seq == 7 and view.source_captured_at == pytest.approx(1.0)
    assert view.input_size == calib.model.input_size
    assert view.backend == "fake"


def test_blob_is_normalized_rgb_nchw(calib: Calib) -> None:
    """前处理口径：NCHW float32、``/255``、RGB 通道序、灰底 114/255 填充。"""
    image = blank_scene(calib.capture.client_w, calib.capture.client_h)
    image[:, :] = (255, 0, 0)  # BGR 纯蓝 ⇒ RGB 通道序下 R=0、B=1
    backend = _FakeBackend(_yolo_output([], []))
    detector = MobDetector(calib, backend=backend)
    detector.detect(to_bgra_view(make_frame(image, captured_at=1.0)), source_seq=1, captured_at=1.0, now=1.01)

    blob = backend.blobs[0]
    assert blob.shape == (1, 3, 384, 640) and blob.dtype == np.float32
    assert blob[0, 0, 200, 200] == pytest.approx(0.0, abs=1e-6)  # R 通道
    assert blob[0, 2, 200, 200] == pytest.approx(1.0, abs=1e-6)  # B 通道
    assert blob.max() <= 1.0 and blob.min() >= 0.0
    pad_value = calib.model.pad_value / 255.0
    assert blob[0, :, 2, 320] == pytest.approx(pad_value, abs=1e-6)  # 顶部 padding 带
    assert calib.model.channel_order == "rgb"


# ---------------------------------------------------------------------- 后处理


def test_low_confidence_is_filtered_out(calib: Calib) -> None:
    backend = _FakeBackend(_yolo_output([(200.0, 150.0, 300.0, 250.0)], [calib.thresholds.det_conf - 0.1]))
    detector = MobDetector(calib, backend=backend)
    view, reason = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert reason is None and view is not None
    # "看了，没有怪" 必须是空元组，不是 None
    assert view.detections == () and view.mobs == ()


def test_empty_anchor_set_is_a_valid_empty_view(calib: Calib) -> None:
    backend = _FakeBackend(np.zeros((1, 5, 0), dtype=np.float32))
    detector = MobDetector(calib, backend=backend)
    view, reason = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert reason is None and view is not None and view.detections == ()


def test_nms_keeps_single_box_from_duplicates(calib: Calib) -> None:
    boxes = [(200.0, 150.0, 300.0, 250.0), (202.0, 152.0, 302.0, 252.0)]
    backend = _FakeBackend(_yolo_output(boxes, [0.9, 0.8]))
    detector = MobDetector(calib, backend=backend)
    view, _ = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert view is not None and len(view.detections) == 1
    assert view.detections[0].conf == pytest.approx(0.9)


def test_boxes_inside_ui_mask_are_dropped(calib: Calib) -> None:
    """buff 栏（ui_mask 900,8,372×40）上的框是 UI 不是怪：必须剔除。"""
    x1, y1 = _to_model(940.0, 12.0)
    x2, y2 = _to_model(1100.0, 44.0)
    backend = _FakeBackend(_yolo_output([(x1, y1, x2, y2)], [0.95]))
    detector = MobDetector(calib, backend=backend)
    view, reason = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert reason is None and view is not None and view.detections == ()


def test_too_small_boxes_are_dropped(calib: Calib) -> None:
    """反变换后短于 ``det_min_box_px`` 的框必然是噪点。"""
    side = (calib.thresholds.det_min_box_px - 2) * SCALE  # 模型坐标 → 客户区后差 2px
    backend = _FakeBackend(_yolo_output([(300.0, 200.0, 300.0 + side, 200.0 + side)], [0.95]))
    detector = MobDetector(calib, backend=backend)
    view, _ = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert view is not None and view.detections == ()


def test_objectness_layout_is_supported(calib: Calib) -> None:
    """带 objectness 的导出（``5+nc`` 通道）：置信度 = objectness × 类别分。"""
    backend = _FakeBackend(
        _yolo_output([(200.0, 150.0, 300.0, 250.0)], [0.9], objectness=0.9)
    )
    detector = MobDetector(calib, backend=backend)
    view, reason = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert reason is None and view is not None and len(view.detections) == 1
    assert view.detections[0].conf == pytest.approx(0.81, abs=1e-4)


def test_n_major_layout_is_supported(calib: Calib) -> None:
    backend = _FakeBackend(_yolo_output([(200.0, 150.0, 300.0, 250.0)], [0.9], layout="n_major"))
    detector = MobDetector(calib, backend=backend)
    view, reason = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert reason is None and view is not None and len(view.detections) == 1


# ---------------------------------------------------------------------- 未产出


def test_backend_failure_returns_none_not_empty(calib: Calib) -> None:
    detector = MobDetector(calib, backend=_BrokenBackend())
    view, reason = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert view is None and reason is Reason.BACKEND_ERROR


def test_unrecognized_output_shape_returns_none(calib: Calib) -> None:
    backend = _FakeBackend(np.zeros((1, 3, 4, 4), dtype=np.float32))  # 既不是 2D 也不是单批
    detector = MobDetector(calib, backend=backend)
    view, reason = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert view is None and reason is Reason.BACKEND_ERROR


def test_missing_model_never_publishes(calib: Calib) -> None:
    """权重缺失：检测器如实报 ``MISSING_MODEL``，慢线槽位必须一直为空。"""
    broken = dataclasses.replace(calib, model=dataclasses.replace(calib.model, path="models/__absent__.onnx"))
    detector = MobDetector(broken)
    assert detector.ready is False and detector.reason is Reason.MISSING_MODEL
    view, reason = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert view is None and reason is Reason.MISSING_MODEL

    lane = SlowLane(broken, lambda: build_scene(broken, captured_at=0.0))
    lane.start()
    try:
        deadline = time.monotonic() + 2.0
        while lane.stats().runs == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert lane.latest() is None
        assert lane.reason is Reason.MISSING_MODEL
    finally:
        lane.stop(timeout=1.0)


def test_detect_rect_out_of_view_reports_reason(calib: Calib) -> None:
    shifted = dataclasses.replace(
        calib, roi=dataclasses.replace(calib.roi, detect_rect=Rect(x=2000, y=0, w=100, h=100))
    )
    backend = _FakeBackend(_yolo_output([(10.0, 10.0, 20.0, 20.0)], [0.9]))
    detector = MobDetector(shifted, backend=backend)
    view, reason = detector.detect(_scene_view(calib), source_seq=1, captured_at=1.0, now=1.01)
    assert view is None and reason is Reason.ROI_OUT_OF_BOUNDS
    assert backend.blobs == []  # 没有 ROI 就不要推理（不做无用功）


# ---------------------------------------------------------------------- ONNX 后端装配


class _FakeSession:
    """假的 ORT 会话：只实现被用到的两个方法。"""

    def __init__(self, output: np.ndarray) -> None:
        self._output = output
        self.input_names: list[str] = []

    def get_inputs(self):
        return [SimpleNamespace(name="images")]

    def run(self, output_names, feeds):
        self.input_names.extend(feeds)
        return [self._output]


def test_onnx_backend_becomes_ready_with_session(calib: Calib) -> None:
    session = _FakeSession(np.zeros((1, 5, 1), dtype=np.float32))
    backend = OnnxCpuBackend(calib.model, session_factory=lambda path: session)
    assert isinstance(backend, InferBackend)
    assert backend.ready is True and backend.reason is None
    assert backend.input_size == calib.model.input_size
    assert backend.infer(np.zeros((1, 3, 384, 640), dtype=np.float32)).shape == (1, 5, 1)
    assert session.input_names == ["images"]  # 输入名取自 session，不写死


def test_onnx_backend_session_failure_is_backend_error(calib: Calib) -> None:
    def _boom(path):
        raise RuntimeError("权重损坏")

    backend = OnnxCpuBackend(calib.model, session_factory=_boom)
    assert backend.ready is False and backend.reason is Reason.BACKEND_ERROR
    assert backend.infer(np.zeros((1, 3, 384, 640), dtype=np.float32)) is None


def test_onnx_backend_infer_failure_degrades_itself(calib: Calib) -> None:
    class _Broken:
        def get_inputs(self):
            return [SimpleNamespace(name="images")]

        def run(self, output_names, feeds):
            raise RuntimeError("EP 挂了")

    backend = OnnxCpuBackend(calib.model, session_factory=lambda path: _Broken())
    assert backend.ready is True
    assert backend.infer(np.zeros((1, 3, 384, 640), dtype=np.float32)) is None
    assert backend.ready is False and backend.reason is Reason.BACKEND_ERROR


def test_full_chain_with_onnx_backend(calib: Calib) -> None:
    """端到端：ONNX 会话 → 解码 → bbox 反变换（证明装配真的通）。"""
    output = _yolo_output([(100.0, 100.0, 200.0, 200.0)], [0.9])
    backend = OnnxCpuBackend(calib.model, session_factory=lambda path: _FakeSession(output))
    detector = MobDetector(calib, backend=backend)
    view, reason = detector.detect(_scene_view(calib), source_seq=3, captured_at=1.0, now=1.02)
    assert reason is None and view is not None and len(view.detections) == 1
    assert view.backend == "onnx_cpu"
    assert view.detections[0].bbox[1] == pytest.approx(_to_client(100.0, 100.0)[1], abs=0.01)
