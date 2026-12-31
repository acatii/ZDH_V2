"""推理后端抽象（M1 只有占位实现，不引入任何推理运行时）。

契约先行：慢线只需要 ``input_size`` / ``ready`` / ``infer(blob)`` 三样东西，
将来接 ONNX Runtime（CPU / OpenVINO EP / DirectML EP）时不必改调用方代码。
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from perception.calib.loader import ModelCfg
from perception.snapshot import Reason


@runtime_checkable
class InferBackend(Protocol):
    """推理后端最小契约；``ready=False`` 时 ``reason`` 必须说明原因。"""

    name: str
    ready: bool
    input_size: tuple[int, int]
    reason: Reason | None

    def infer(self, blob: Any) -> Any | None:
        """跑一次推理；未就绪或异常时返回 ``None``（**不抛异常、不返回假结果**）。"""
        ...


class NullBackend:
    """M1 占位后端：不加载模型、不分配张量，只如实声明"没有"。

    这是刻意的：先把"空集 vs 未知"的语义打通，避免将来接入真模型时用 0 个检测框
    冒充"清图完成"。
    """

    __slots__ = ("input_size",)

    name = "none"
    ready = False
    reason = Reason.DISABLED

    def __init__(self, input_size: tuple[int, int] = (0, 0)) -> None:
        self.input_size = input_size

    def infer(self, blob: Any) -> Any | None:  # noqa: ARG002 - 占位实现不消费输入
        return None


def create_backend(cfg: ModelCfg) -> InferBackend:
    """按 ``model.backend_preference`` 创建后端。

    M1 明确不做推理加速选型落地（见 ``docs/PERCEPTION_DESIGN.md`` §6.3）：
    这里恒返回 ``NullBackend``，等 M3 提供 ONNX 后再按 openvino → dml → cpu 顺序探测。
    """
    return NullBackend(cfg.input_size)
