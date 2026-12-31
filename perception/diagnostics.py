"""感知诊断：分阶段耗时统计 + 降级状态机（纯逻辑，时间一律由调用方传入）。

为什么要单独一层：`core.step()` 里只允许读快照，不能做统计；而"为什么变笨了"必须能被
UI 显示、被回放复现。因此统计与降级都做成**纯内存、无外部时钟**的小对象。
"""

from __future__ import annotations

from collections import deque

import numpy as np

#: 每个阶段保留的样本数：60Hz 下约 5 秒窗口，足够算 p99 又不占内存。
_DEFAULT_CAPACITY = 300
#: 降级判定窗口：连续多少个统计窗口异常才升档（设计 §5.4）。
_DEFAULT_LEVEL_UP_WINDOWS = 3
#: 统计窗口最小间隔（秒）：避免 60Hz 下每帧都翻档。
_DEFAULT_WINDOW_SEC = 1.0


class StageTimers:
    """分阶段环形耗时统计；p 分位数按需重算（不在每帧都排序）。"""

    __slots__ = ("_capacity", "_samples")

    def __init__(self, capacity: int = _DEFAULT_CAPACITY) -> None:
        if capacity <= 0:
            raise ValueError("capacity 必须为正")
        self._capacity = int(capacity)
        self._samples: dict[str, deque[float]] = {}

    def record(self, stage: str, elapsed_ms: float) -> None:
        """记录一次阶段耗时（毫秒）；非法值直接忽略，避免把 nan 传进统计。"""
        if not np.isfinite(elapsed_ms) or elapsed_ms < 0:
            return
        bucket = self._samples.get(stage)
        if bucket is None:
            bucket = deque(maxlen=self._capacity)
            self._samples[stage] = bucket
        bucket.append(float(elapsed_ms))

    def percentile(self, stage: str, q: float = 99.0) -> float:
        """某阶段的 p 分位耗时（毫秒）；无样本返回 0.0。"""
        bucket = self._samples.get(stage)
        if not bucket:
            return 0.0
        return float(np.percentile(np.fromiter(bucket, dtype=np.float64), q))

    def reset(self) -> None:
        self._samples.clear()


class DegradedGovernor:
    """降级状态机：连续 3 个统计窗口异常升一档，连续 3 个窗口正常降一档。"""

    __slots__ = ("_level", "_since", "_bad", "_good", "_last_eval", "_up", "_window")

    def __init__(
        self,
        *,
        level_up_windows: int = _DEFAULT_LEVEL_UP_WINDOWS,
        window_sec: float = _DEFAULT_WINDOW_SEC,
    ) -> None:
        self._level = 0
        self._since = 0.0
        self._bad = 0
        self._good = 0
        self._last_eval: float | None = None
        self._up = int(level_up_windows)
        self._window = float(window_sec)

    @property
    def level(self) -> int:
        return self._level

    def reset(self, now: float = 0.0) -> None:
        self._level = 0
        self._since = now
        self._bad = 0
        self._good = 0
        self._last_eval = None

    def observe(self, now: float, *, bad: bool, reason: str | None = None):
        """喂一次观测；只在跨过窗口边界时改变档位（确定性，可回放）。"""
        from perception.snapshot import DegradedState

        if self._last_eval is None:
            self._last_eval = now
        if now - self._last_eval < self._window:
            return DegradedState(self._level, (), self._since)
        self._last_eval = now
        if bad:
            self._bad += 1
            self._good = 0
        else:
            self._good += 1
            self._bad = 0
        if self._level < 3 and self._bad >= self._up:
            self._level += 1
            self._since = now
            self._bad = 0
        elif self._level > 0 and self._good >= self._up:
            self._level -= 1
            self._since = now
            self._good = 0
        reasons = (reason,) if (bad and reason) else ()
        return DegradedState(self._level, reasons, self._since)
