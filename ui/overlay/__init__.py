"""Overlay 子包：B 档调试画布的绘制指令层 + 录制序列重放（纯旁路只读）。

职责边界（spec §8.1、§16.1）：

- 只消费 ``ui.protocol.snapshot_codec.WorldSnapshotSummary``（由遥测只读接口或录制文件提供）；
- 不发命令、不续租、不写共享内存——渲染层拿不到任何写句柄；
- 不 import PySide6：Qt 后端是后续 M1 的一层“``DrawOp`` → QPainter”翻译，不是本层的依赖。
"""

from __future__ import annotations

from ui.overlay.recording import (
    RecordingError,
    RecordingPlayer,
    dump_recording,
    load_recording,
)
from ui.overlay.renderer import (
    Canvas,
    DrawOp,
    OverlayRenderer,
    Tier,
    ViewTransform,
)

__all__ = [
    "Canvas",
    "DrawOp",
    "OverlayRenderer",
    "Tier",
    "ViewTransform",
    "RecordingError",
    "RecordingPlayer",
    "dump_recording",
    "load_recording",
]
