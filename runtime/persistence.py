"""runtime.persistence：落盘分流（黑匣子全量 / `replay_v2` 条件落盘）。

铁律落地的最后一步：**物理没接线，就不许产生可入库的记忆**。
`WorldSnapshot.physics_signature is None` 时：
- 黑匣子照写（排障要 60Hz 轨迹，与能否入库无关）；
- `replay_v2` **跳过**，并记录跳过原因，供 Dashboard/日志展示“为什么这段没进记忆”。

为什么不在 `ReplayRecord` 里容忍 `None`：那会逼着契约加 `str | None` 并触发升版；
而且在类型层面允许“空指纹记录”本身就是鼓励生成不可归桶的脏数据。入口拒绝更靠前、更便宜。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from core.contracts import WorldSnapshot

# 跳过原因（字符串常量，避免各处手写导致统计口径分裂）
SKIP_UNWIRED_PHYSICS = "unwired_physics"


class BlackboxSink(Protocol):
    """黑匣子落盘口：60Hz 轨迹 + 低频 JPEG，与能否入库无关。"""

    def write(self, snapshot: WorldSnapshot) -> None:
        """写入一帧快照。"""
        ...


class ReplaySink(Protocol):
    """`replay_v2` 落盘口：只接受物理已接线的帧。"""

    def write(self, snapshot: WorldSnapshot) -> None:
        """写入一帧可回放样本。"""
        ...


@dataclass(frozen=True, slots=True)
class PersistDecision:
    """一帧的落盘决定（可审计）。"""

    write_blackbox: bool
    write_replay: bool
    skip_reason: str | None = None


@dataclass
class PersistStats:
    """落盘计数（Dashboard 只读展示）。"""

    frames: int = 0
    replay_written: int = 0
    replay_skipped: int = 0
    skip_reasons: dict[str, int] = field(default_factory=dict)

    def record(self, decision: PersistDecision) -> None:
        """累计一次决定。"""
        self.frames += 1
        if decision.write_replay:
            self.replay_written += 1
            return
        self.replay_skipped += 1
        reason = decision.skip_reason or "unknown"
        self.skip_reasons[reason] = self.skip_reasons.get(reason, 0) + 1


def decide_persistence(snapshot: WorldSnapshot) -> PersistDecision:
    """只看快照就能决定的落盘路由（纯函数，便于单测）。"""
    if snapshot.physics_signature is None:
        return PersistDecision(write_blackbox=True, write_replay=False, skip_reason=SKIP_UNWIRED_PHYSICS)
    return PersistDecision(write_blackbox=True, write_replay=True, skip_reason=None)


class PersistRouter:
    """把快照分发到两个落盘口，并统计跳过原因。"""

    def __init__(self, *, blackbox: BlackboxSink, replay: ReplaySink | None = None) -> None:
        self._blackbox = blackbox
        self._replay = replay
        self._stats = PersistStats()

    @property
    def stats(self) -> PersistStats:
        """落盘统计。"""
        return self._stats

    def route(self, snapshot: WorldSnapshot) -> PersistDecision:
        """按决定落盘；返回本次决定（调用方可直接用于日志/Overlay）。"""
        decision = decide_persistence(snapshot)
        if decision.write_blackbox:
            self._blackbox.write(snapshot)
        if decision.write_replay:
            if self._replay is None:
                decision = PersistDecision(
                    write_blackbox=True,
                    write_replay=False,
                    skip_reason="replay_sink_absent",
                )
            else:
                self._replay.write(snapshot)
        self._stats.record(decision)
        return decision


__all__ = [
    "SKIP_UNWIRED_PHYSICS",
    "BlackboxSink",
    "ReplaySink",
    "PersistDecision",
    "PersistStats",
    "PersistRouter",
    "decide_persistence",
]
