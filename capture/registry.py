"""抓屏后端注册表：按优先级 + 白名单产出降级链，新后端零侵入接入。

扩展口（对应文档 §1.8）：
- 未来双机采集卡 / 共享内存源只需实现 ``FrameSource`` 并 ``register()``，监督器无需改动；
- 后端优先级用 ``priority`` 类属性表达，数值越小越优先；同级则按 ``allow_backends`` 中
  的出现顺序决定（这样 PrintWindow 与 mss 的先后可以由配置表达，而不必改代码）。
"""

from __future__ import annotations

from typing import Callable

from capture.config import CaptureConfig
from capture.frame import CaptureError, FrameSource, ProbeResult


class CaptureRegistry:
    """后端类注册表（只存类型与优先级，不持有实例）。"""

    __slots__ = ("_classes", "_probe_cache")

    def __init__(self) -> None:
        self._classes: dict[str, type] = {}
        self._probe_cache: dict[str, ProbeResult] = {}

    # ---------------------------------------------------------------- 注册

    def register(self, source_cls: type, *, replace: bool = False) -> None:
        """登记一个 ``FrameSource`` 实现类。"""
        name = getattr(source_cls, "backend", None)
        if not isinstance(name, str) or not name:
            raise ValueError(f"{source_cls!r} 缺少 backend 类属性")
        if not hasattr(source_cls, "priority"):
            raise ValueError(f"{source_cls!r} 缺少 priority 类属性")
        if not replace and name in self._classes:
            raise ValueError(f"后端重复登记: {name}")
        self._classes[name] = source_cls
        self._probe_cache.pop(name, None)

    def unregister(self, name: str) -> None:
        """移除登记（不抛异常，便于测试清理）。"""
        self._classes.pop(name, None)
        self._probe_cache.pop(name, None)

    @property
    def names(self) -> tuple[str, ...]:
        """已登记的后端名（按登记顺序）。"""
        return tuple(self._classes)

    # ---------------------------------------------------------------- 探测

    def probe(self, name: str, cfg: CaptureConfig) -> ProbeResult:
        """探测单个后端；异常一律归一成"不可用"，绝不让探测把进程带崩。"""
        cls = self._classes.get(name)
        if cls is None:
            return ProbeResult.unavailable(f"未登记的后端: {name}")
        if name in self._probe_cache:
            return self._probe_cache[name]
        instance = None
        try:
            instance = cls(cfg)
            result = instance.probe(cfg)
        except CaptureError as exc:  # 采集层自定义异常：正常降级
            result = ProbeResult.unavailable(f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 - 探测阶段必须隔离任意实现缺陷
            result = ProbeResult.unavailable(f"probe 异常 {type(exc).__name__}: {exc}")
        finally:
            if instance is not None:
                try:
                    instance.close()
                except Exception:  # noqa: BLE001 - 关闭失败不影响探测结论
                    pass
        self._probe_cache[name] = result
        return result

    def probe_all(self, cfg: CaptureConfig) -> tuple[tuple[str, ProbeResult], ...]:
        """按降级链顺序探测全部白名单后端。"""
        return tuple((name, self.probe(name, cfg)) for name in self._ordered_names(cfg))

    # ---------------------------------------------------------------- 构建

    def _ordered_names(self, cfg: CaptureConfig) -> tuple[str, ...]:
        """按 (priority, 白名单出现序) 排序，过滤未登记项。"""
        order = {name: idx for idx, name in enumerate(cfg.allow_backends)}
        known = [n for n in cfg.allow_backends if n in self._classes]
        return tuple(sorted(known, key=lambda n: (getattr(self._classes[n], "priority", 100), order[n])))

    def build(self, name: str, cfg: CaptureConfig) -> FrameSource:
        """实例化指定后端（不 open）。"""
        cls = self._classes.get(name)
        if cls is None:
            raise KeyError(f"未登记的后端: {name}")
        return cls(cfg)

    def build_chain(
        self,
        cfg: CaptureConfig,
        *,
        only_available: bool = True,
        probe: Callable[[str, CaptureConfig], ProbeResult] | None = None,
    ) -> tuple[tuple[str, FrameSource | None, ProbeResult], ...]:
        """产出完整降级链：``(后端名, 实例或 None, 探测结果)``。

        ``only_available=False`` 时仍返回不可用项（实例为 None），便于日志把"为什么跳过后端"
        写清楚；监督器只对实例非 None 的项排优先级。
        """
        probe_fn = probe or self.probe
        chain: list[tuple[str, FrameSource | None, ProbeResult]] = []
        for name in self._ordered_names(cfg):
            result = probe_fn(name, cfg)
            if result.available:
                chain.append((name, self.build(name, cfg), result))
            elif not only_available:
                chain.append((name, None, result))
        return tuple(chain)


def build_default_registry(
    *,
    include_fake: bool = False,
    include_mss: bool = True,
) -> CaptureRegistry:
    """装配默认注册表：DXGI → BitBlt → PrintWindow → mss（+ 可选 fake）。

    后端模块在 import 期不加载任何原生库；真正的 DLL/COM 只在 ``probe``/``open`` 时触碰，
    因此本函数在非 Windows 上也能安全调用（对应后端探测为"不可用"）。
    """
    registry = CaptureRegistry()

    from capture.backends.dxgi import DxgiSource
    from capture.backends.gdi import BitBltSource, PrintWindowSource

    registry.register(DxgiSource)
    registry.register(BitBltSource)
    registry.register(PrintWindowSource)

    if include_mss:
        from capture.backends.mss import MssSource

        registry.register(MssSource)

    if include_fake:
        from capture.backends.fake import FakeFrameSource

        registry.register(FakeFrameSource)

    return registry


__all__ = ["CaptureRegistry", "build_default_registry"]
