"""perception：感知拆解台（快线/慢线各自 LatestSlot，读不到返回 None）。

只依赖 ``core``（可读 ``capture.Frame`` 的结构化契约），禁止 import ``world_model`` / ``decision``。

对外最小入口：
- ``PerceptionHub(calib).tick(now) -> PerceptionSnapshot``：``core.step()`` 每帧调用；
- ``load_calib()``：加载并严格校验标定；
- ``perception.synth.build_scene()``：纯内存合成帧，CI 无真机也能驱动整条快线。
"""

from perception.calib.loader import Calib, CalibError, load_calib
from perception.hub import PerceptionHub
from perception.snapshot import (
    AnomalyFlags,
    AnomalyKind,
    BuffSlot,
    CalibAlert,
    CameraState,
    DegradedState,
    MinimapDot,
    MinimapState,
    MobDetection,
    MobView,
    NameTagState,
    PerceptionCalibError,
    PerceptionHealth,
    PerceptionSnapshot,
    Ratio,
    Reason,
)

__all__ = [
    "AnomalyFlags",
    "AnomalyKind",
    "BuffSlot",
    "Calib",
    "CalibAlert",
    "CalibError",
    "CameraState",
    "DegradedState",
    "MinimapDot",
    "MinimapState",
    "MobDetection",
    "MobView",
    "NameTagState",
    "PerceptionCalibError",
    "PerceptionHealth",
    "PerceptionHub",
    "PerceptionSnapshot",
    "Ratio",
    "Reason",
    "load_calib",
]
