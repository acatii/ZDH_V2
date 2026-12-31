"""推理后端：ONNX Runtime CPU 实链路 + "如实声明没模型"的占位实现。

契约先行：慢线只需要 ``input_size`` / ``ready`` / ``infer(blob)`` 三样东西。

铁律（对应设计 §5.1 与 §6.3）：
1. **权重缺失 → 未产出**：文件不存在返回 ``NullBackend(reason=MISSING_MODEL)``，
   绝不返回"0 个检测框"（``()`` 是"看了没有"，``None`` 才是"没看到"）；
2. **建会话失败 → 未产出**：``onnxruntime`` 未安装、权重损坏、EP 不可用一律
   ``ready=False`` + ``BACKEND_ERROR``，不抛异常打断慢线线程；
3. ``infer`` 出错后立刻自降级（``ready=False``），避免每帧都撞同一面墙；
4. 只落地 **CPUExecutionProvider**：OpenVINO / DirectML EP 的选型数字尚无目标机实测
   （设计 §15.6 第 2 条），宁可先跑 CPU 也不假装已加速。

线程数必须显式设置：实测同一台机器 6 线程 → 1 线程慢 2.2×，而集显笔记本上把核吃满
会抢游戏线程，所以 ``intra_op_threads`` 由标定给定，不接受 ORT 默认值。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from perception.calib.loader import ModelCfg, resolve_asset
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
    """没有后端的后端：不加载模型、不分配张量，只如实声明"没有"。

    这是刻意的：先把"空集 vs 未知"的语义打通，避免将来接入真模型时用 0 个检测框
    冒充"清图完成"。``reason`` 必须区分"没配"（DISABLED）与"配了但文件/运行时缺失"
    （MISSING_MODEL / BACKEND_ERROR）。
    """

    __slots__ = ("input_size", "name", "ready", "reason")

    def __init__(
        self,
        input_size: tuple[int, int] = (0, 0),
        reason: Reason = Reason.DISABLED,
        name: str = "none",
    ) -> None:
        self.input_size = input_size
        self.name = name
        self.ready = False
        self.reason = reason

    def infer(self, blob: Any) -> Any | None:  # noqa: ARG002 - 占位实现不消费输入
        return None


class OnnxCpuBackend:
    """ONNX Runtime + CPUExecutionProvider；构造期失败绝不抛异常，只降级。

    ``session_factory`` 用于 CI 注入假会话（无 onnxruntime 也能验证解码链路），
    生产路径下它是 ``None``，走真实 ``InferenceSession``。
    """

    __slots__ = ("input_size", "ready", "reason", "_session", "_input_name", "_path")

    name = "onnx_cpu"

    def __init__(
        self,
        cfg: ModelCfg,
        *,
        path: str | Path | None = None,
        session_factory: Callable[[Path], Any] | None = None,
    ) -> None:
        self.input_size = cfg.input_size
        self._path = Path(path) if path is not None else resolve_asset(cfg.path)
        self._session: Any | None = None
        self._input_name = ""
        # 默认按"建会话失败"收场：任何提前 return 都不会让 ready 变成 True
        self.ready = False
        self.reason = Reason.BACKEND_ERROR
        session = self._build_session(cfg, session_factory)
        if session is None:
            return
        try:
            inputs = session.get_inputs()
            if not inputs:
                return
            self._input_name = str(inputs[0].name)
        except Exception:  # pragma: no cover - 只可能出现在异常实现上
            return
        self._session = session
        self.ready = True
        self.reason = None

    def _build_session(self, cfg: ModelCfg, session_factory: Callable[[Path], Any] | None) -> Any | None:
        if session_factory is not None:
            try:
                return session_factory(self._path)
            except Exception:
                return None
        try:  # onnxruntime 是可选依赖：没装就是"环境缺件"，不是程序 bug
            import onnxruntime as ort
        except Exception:
            return None
        try:
            options = ort.SessionOptions()
            options.intra_op_num_threads = max(1, int(cfg.intra_op_threads))
            options.inter_op_num_threads = 1
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            return ort.InferenceSession(
                str(self._path), sess_options=options, providers=["CPUExecutionProvider"]
            )
        except Exception:
            return None

    def infer(self, blob: Any) -> Any | None:
        """跑一次推理并返回首个输出张量；任何异常都降级为 ``None`` 并停用后端。"""
        session = self._session
        if session is None or not self.ready:
            return None
        try:
            outputs = session.run(None, {self._input_name: blob})
        except Exception:
            self.ready = False
            self.reason = Reason.BACKEND_ERROR
            return None
        if not outputs:
            self.ready = False
            self.reason = Reason.BACKEND_ERROR
            return None
        return outputs[0]


def create_backend(cfg: ModelCfg, root: str | Path | None = None) -> InferBackend:
    """按标定创建后端：权重缺失直接 ``MISSING_MODEL``，存在则交给 ORT。

    ``root`` 只影响相对路径的解析基准（默认仓库根）；测试可指向临时目录。
    """
    if root is None:
        path = resolve_asset(cfg.path)
    else:
        candidate = Path(cfg.path)
        path = candidate if candidate.is_absolute() else Path(root) / candidate
    if not path.is_file():
        return NullBackend(cfg.input_size, reason=Reason.MISSING_MODEL)
    return OnnxCpuBackend(cfg, path=path)
