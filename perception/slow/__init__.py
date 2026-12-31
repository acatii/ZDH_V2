"""慢线：独立线程 + 可插拔推理后端（ONNX Runtime CPU）+ Buff 素材配置口。"""

from perception.slow.backend import InferBackend, NullBackend, OnnxCpuBackend, create_backend
from perception.slow.buffs import (
    BuffIconCatalog,
    BuffTracker,
    STATE_ABSENT,
    STATE_MAYBE_ABSENT,
    STATE_MAYBE_PRESENT,
    STATE_PRESENT,
)
from perception.slow.detector import MobDetector, nms_indices
from perception.slow.ui_mask import build_ui_mask, center_in_mask, filter_boxes, keep_box
from perception.slow.worker import DEFAULT_RATE_HZ, MAX_RATE_HZ, MIN_RATE_HZ, SlowLane, SlowStats

__all__ = [
    "BuffIconCatalog",
    "BuffTracker",
    "DEFAULT_RATE_HZ",
    "InferBackend",
    "MAX_RATE_HZ",
    "MIN_RATE_HZ",
    "MobDetector",
    "NullBackend",
    "OnnxCpuBackend",
    "STATE_ABSENT",
    "STATE_MAYBE_ABSENT",
    "STATE_MAYBE_PRESENT",
    "STATE_PRESENT",
    "SlowLane",
    "SlowStats",
    "build_ui_mask",
    "center_in_mask",
    "create_backend",
    "filter_boxes",
    "keep_box",
    "nms_indices",
]
