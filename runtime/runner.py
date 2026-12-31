"""runtime：最小 60Hz 串联 Runner（capture → perception → world_model → WorldSnapshot）。

边界说明（这条边界是刻意的）：
- 本模块**不 import `capture` / `perception`**，只依赖它们暴露的“只读最新值”端口（Protocol）。
  这样感知同事重构内部结构时，唯一需要改的是这里的适配，核心与测试不受影响；
- 时钟、sleep、文件写入全部发生在本层（`runtime` 是外壳，允许 IO）；`world_model` 一行 IO 都没有；
- 无数据帧不写黑板（返回 `None`）——宁可空转，也不让闭环拿上一帧冒充这一帧。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Protocol

from config.physics_resolver import resolve_physics
from config.timing import FRAME_DT_SEC, FRAME_HZ
from core.contracts import FramePacket, WorldSnapshot
from core.failcodes import FailCode
from runtime.adapters import failcodes_from_snapshot
from runtime.recording import ReplayTrace, snapshot_digest
from world_model.inputs import FastView, LocalizationInputs, SlowView, WorldModelConfig
from world_model.model import WorldModel, inputs_from_frame


class FrameSourcePort(Protocol):
    """采集端口：`capture` 只需实现这一个方法（内部用 LatestSlot 保证只给最新帧）。"""

    def latest(self) -> FramePacket | None:
        """返回最新帧；从未产出或已作废时返回 None。"""
        ...


class FastLinePort(Protocol):
    """快线端口：`perception` 的快线只读结果。"""

    def latest(self) -> FastView | None:
        """返回最新快线结果；不可用返回 None。"""
        ...


class SlowLinePort(Protocol):
    """慢线端口：`perception` 的慢线只读结果。"""

    def latest(self) -> SlowView | None:
        """返回最新慢线结果；不可用返回 None。"""
        ...


class PerceptionSnapshotPort(Protocol):
    """感知快照端口：用于取诊断信息（失效码），字段按 duck typing 读取。"""

    def latest_snapshot(self) -> Any | None:
        """返回最新感知快照对象；不可用返回 None。"""
        ...


class NullFrameSource:
    """空采集源：离线单测 / 无窗口时使用（永远返回 None，不产生假数据）。"""

    def latest(self) -> FramePacket | None:
        return None


@dataclass
class RunnerStats:
    """运行统计（Dashboard 只读展示用）。"""

    ticks: int = 0
    snapshots: int = 0
    empty_ticks: int = 0

    @property
    def empty_ratio(self) -> float:
        """空转比例：持续偏高说明采集或感知掉线。"""
        return 0.0 if self.ticks == 0 else self.empty_ticks / self.ticks


class Runner:
    """把四个阶段串成一帧闭环，并按需把输入+摘要录成可离线双跑的序列。"""

    def __init__(
        self,
        config: WorldModelConfig,
        *,
        frame_source: FrameSourcePort,
        fast_line: FastLinePort | None = None,
        slow_line: SlowLinePort | None = None,
        snapshot_source: PerceptionSnapshotPort | None = None,
        map_id: str = "",
        physics_signature: str | None = None,
        record: bool = True,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        # 物理指纹由 runtime 注入并透传：None = 尚未接线，绝不写空串（B2）
        if physics_signature is not None:
            config = replace(config, physics_signature=physics_signature)
        self._model = WorldModel(config, map_id=map_id)
        self._frame_source = frame_source
        self._fast_line = fast_line
        self._slow_line = slow_line
        self._snapshot_source = snapshot_source
        self._map_id = map_id
        self._record = record
        self._clock = clock
        self._stats = RunnerStats()
        self._inputs: list[LocalizationInputs] = []
        self._digests: list[str] = []
        self._snapshots: list[WorldSnapshot] = []

    @staticmethod
    def resolve_physics_signature(
        speed_pct: object = 100.0,
        jump_pct: object = 100.0,
        *,
        path: str | None = None,
    ) -> str:
        """阶段 A 接线点：用 `config.physics_resolver` 解出真实指纹交给 `Runner`。

        用法：`Runner(cfg, physics_signature=Runner.resolve_physics_signature(120, 100), ...)`。
        """
        return resolve_physics(speed_pct, jump_pct, path=path).physics_signature

    # ---- 只读属性 ----

    @property
    def stats(self) -> RunnerStats:
        """运行统计。"""
        return self._stats

    @property
    def model(self) -> WorldModel:
        """底层世界模型（排障/断言用，运行期不应改写其状态）。"""
        return self._model

    @property
    def map_id(self) -> str:
        """当前地图 id。"""
        return self._map_id

    def set_map_id(self, map_id: str) -> None:
        """切换地图（由阶段 A 烘焙完成后调用）；模型会在下一帧发 MAP_CHANGED。"""
        self._map_id = map_id

    def drain_failcodes(self) -> tuple[FailCode, ...]:
        """取走本层累积的失效码。"""
        return self._model.drain_failcodes()

    # ---- 单帧 ----

    def tick(self) -> WorldSnapshot | None:
        """推进一帧；三个来源都没有可用数据时返回 None（不写黑板）。"""
        self._stats.ticks += 1
        frame = self._frame_source.latest()
        fast = self._fast_line.latest() if self._fast_line is not None else None
        slow = self._slow_line.latest() if self._slow_line is not None else None

        now = self._pick_now(frame, fast, slow)
        if now is None:
            self._stats.empty_ticks += 1
            return None

        inputs = inputs_from_frame(
            frame,
            map_id=self._map_id,
            now=now,
            fast=fast,
            slow=slow,
        )
        snapshot = self._model.update(inputs)
        if self._snapshot_source is not None:
            # 感知侧的诊断名 → FailCode 的边界转换只发生在这里（coerce_failcode 的唯一调用点）
            self._model.report_failcodes(failcodes_from_snapshot(self._snapshot_source.latest_snapshot()))
        self._stats.snapshots += 1
        if self._record:
            self._inputs.append(inputs)
            self._snapshots.append(snapshot)
            self._digests.append(snapshot_digest(snapshot))
        return snapshot

    @staticmethod
    def _pick_now(
        frame: FramePacket | None,
        fast: FastView | None,
        slow: SlowView | None,
    ) -> float | None:
        """时间戳优先级：帧 → 快线 → 慢线；都没有就空转，绝不用 0 冒充时间。"""
        if frame is not None:
            return frame.captured_at
        if fast is not None:
            return fast.captured_at
        if slow is not None:
            return slow.captured_at
        return None

    # ---- 连续运行 ----

    def run(
        self,
        max_ticks: int | None = None,
        *,
        pace: bool = True,
        sleep: Callable[[float], None] = time.sleep,
        should_stop: Callable[[], bool] | None = None,
    ) -> int:
        """按 60Hz 节奏推进（`pace=False` 时全速跑，供离线压测）。返回实际推进帧数。"""
        started = self._clock()
        executed = 0
        while max_ticks is None or executed < max_ticks:
            if should_stop is not None and should_stop():
                break
            self.tick()
            executed += 1
            if pace:
                target = started + executed * FRAME_DT_SEC
                delay = target - self._clock()
                if delay > 0:
                    sleep(delay)
        return executed

    def reset(self, *, map_id: str | None = None) -> None:
        """复位模型与录制缓冲（换会话时用）。"""
        self._model.reset(map_id=map_id if map_id is not None else self._map_id)
        if map_id is not None:
            self._map_id = map_id
        self._stats = RunnerStats()
        self._inputs.clear()
        self._digests.clear()
        self._snapshots.clear()

    # ---- 录制产物 ----

    @property
    def trace(self) -> ReplayTrace:
        """当前录制（输入 + 摘要 + 完整快照），可直接用于 M1-9 双跑校验。"""
        return ReplayTrace(
            map_id=self._map_id,
            inputs=tuple(self._inputs),
            digests=tuple(self._digests),
            snapshots=tuple(self._snapshots),
        )


__all__ = [
    "FRAME_HZ",
    "FrameSourcePort",
    "FastLinePort",
    "SlowLinePort",
    "NullFrameSource",
    "RunnerStats",
    "Runner",
]
