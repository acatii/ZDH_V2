"""capture：抓屏与采集（DXGI→BitBlt→PrintWindow/mss 降级），后台单槽容量 1。

对外只交付两样东西：
1. ``FramePacket``（唯一元信息契约）——随 ``CapturedFrame.packet`` 发布到单槽；
2. ``SafetyAction`` 流——升档时的首个动作必为 ``RELEASE_ALL``（先全松键，再切状态）。

铁律：
- 只依赖 ``core``；禁止 import perception / world_model / decision / skills；
- 采集线程不阻塞上层：读不到帧就返回 None，绝不排队等待；
- 后端实现不抛异常给线程，一律用 ``GrabResult`` 表达失败。

典型用法::

    from capture import CaptureConfig, CaptureService, build_default_registry

    cfg = CaptureConfig(window_title_keyword="MapleStory")
    chain = [(name, src) for name, src, _ in build_default_registry().build_chain(cfg)]
    service = CaptureService(chain, cfg)
    service.start()
    frame = service.latest()            # 超过精确动作门限会自动返回 None
    for action in service.drain_actions():
        ...                             # 交给 hardware_shell 执行
"""

from __future__ import annotations

from capture.calibration import CalibrationMismatch, ExpectedGeometry
from capture.config import (
    BACKEND_BITBLT,
    BACKEND_DXGI,
    BACKEND_FAKE,
    BACKEND_MSS,
    BACKEND_PRINTWINDOW,
    DEFAULT_ALLOW_BACKENDS,
    CaptureConfig,
    SafetyConfig,
)
from capture.frame import (
    BYTES_PER_PIXEL,
    PIX_FMT_BGRA8,
    BufferPool,
    CapturedFrame,
    CaptureError,
    CaptureOpenError,
    FrameSource,
    FrameSurface,
    GrabResult,
    GrabStatus,
    ProbeResult,
    RawFrame,
    SourceHealth,
    SourceState,
)
from capture.registry import CaptureRegistry, build_default_registry
from capture.safety import (
    ActionKind,
    SafetyAction,
    SafetyLevel,
    SafetySnapshot,
    SafetyStateMachine,
    Trigger,
)
from capture.supervisor import (
    CaptureCore,
    CaptureService,
    CaptureSnapshot,
    is_black_surface,
    measure_luma,
)

__all__ = [
    # 配置
    "CaptureConfig",
    "SafetyConfig",
    "DEFAULT_ALLOW_BACKENDS",
    "BACKEND_DXGI",
    "BACKEND_BITBLT",
    "BACKEND_PRINTWINDOW",
    "BACKEND_MSS",
    "BACKEND_FAKE",
    # 标定守卫（尺寸 / DPI 不符即拒绝硬跑）
    "ExpectedGeometry",
    "CalibrationMismatch",
    # 帧与像素
    "FramePacket",
    "CapturedFrame",
    "FrameSurface",
    "BufferPool",
    "RawFrame",
    "GrabResult",
    "GrabStatus",
    "SourceHealth",
    "SourceState",
    "ProbeResult",
    "FrameSource",
    "CaptureError",
    "CaptureOpenError",
    "BYTES_PER_PIXEL",
    "PIX_FMT_BGRA8",
    # 注册表
    "CaptureRegistry",
    "build_default_registry",
    # 监督器
    "CaptureCore",
    "CaptureService",
    "CaptureSnapshot",
    "measure_luma",
    "is_black_surface",
    # 安全
    "SafetyLevel",
    "SafetyAction",
    "SafetySnapshot",
    "SafetyStateMachine",
    "Trigger",
    "ActionKind",
]

# FramePacket 在 __all__ 里但来自 core.contracts，这里显式再导出，避免使用方到处找来源。
from core.contracts import FramePacket  # noqa: E402  (放在末尾以强调"契约来自 core")
