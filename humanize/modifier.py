"""拟人化修饰：给硬件指令加一点“人味”，但**绝不提速、绝不侵入安全路径**。

为什么需要它：纯机械的键序在录像/行为上非常扎眼（每个点按都是固定的 40ms、每次都贴着
理论最早起手）。加一点抖动能让节奏更像真人，但抖动本身是**风险**，因此三条硬约束：

1. **单调不提速**：只允许「延后起手」与「缩短保持」——`delay_ms` 只会变大、`hold_ms` 只会变小。
   这样任何抖动都不可能让角色比理想指令更快，因果上不会因拟人化而超速/超距。
2. **安全路径一字不动**：`release_all`、急停、失焦让权等指令原样透传，且**不消耗随机数**
   （否则“这帧是否发生安全事件”会改变后续随机序列，回放分叉）。
3. **带种子**：抖动全部来自注入的 `RandomSource`，同种子必得同一串抖动。

`hold`（持续按住）类键没有“时长”可抖，因此拟人化只作用于 `pulses`（点按）：
`desired_holds` 只在指令被改写时变化，抖动它等于改控制律，不属于“加人味”的范畴。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from core.contracts import KeyPulse, ShellCommand
from core.random_source import RandomSource

# 点按保持时长的抖动上限（毫秒）：只会往上减，不会往上加。
PULSE_HOLD_JITTER_MS = 15

# 起手延迟的抖动上限（毫秒）：只会往后延，不会提前。
PULSE_DELAY_JITTER_MS = 40

# 保持时长下限（毫秒）：压到 0 的脉冲在固件里等于“没按”，会丢掉整次点按。
MIN_PULSE_HOLD_MS = 5


@dataclass(frozen=True, slots=True)
class HumanizeConfig:
    """抖动幅度配置（默认值即工程初值，M3 用实测操作节奏校准）。"""

    hold_jitter_ms: int = PULSE_HOLD_JITTER_MS
    delay_jitter_ms: int = PULSE_DELAY_JITTER_MS
    min_hold_ms: int = MIN_PULSE_HOLD_MS

    def __post_init__(self) -> None:
        if self.hold_jitter_ms < 0:
            raise ValueError(f"hold_jitter_ms 不得为负: {self.hold_jitter_ms}")
        if self.delay_jitter_ms < 0:
            raise ValueError(f"delay_jitter_ms 不得为负: {self.delay_jitter_ms}")
        if self.min_hold_ms <= 0:
            raise ValueError(f"min_hold_ms 必须为正: {self.min_hold_ms}")


DEFAULT_HUMANIZE_CONFIG = HumanizeConfig()


class HumanizeModifier:
    """按种子抖动 `pulses`；对安全指令完全透传。"""

    def __init__(
        self, rng: RandomSource, config: HumanizeConfig = DEFAULT_HUMANIZE_CONFIG
    ) -> None:
        self._rng = rng
        self._config = config

    @property
    def config(self) -> HumanizeConfig:
        return self._config

    def apply(self, command: ShellCommand, *, safety: bool = False) -> ShellCommand:
        """返回修饰后的指令；`safety=True` 或急停指令原样返回且不抽样。"""
        if safety or command.release_all:
            return command
        if not command.pulses:
            return command
        cfg = self._config
        jittered: list[KeyPulse] = []
        for pulse in command.pulses:
            # 抽样顺序固定（先保持、后延迟），改顺序等于换随机序列
            hold_cut = self._rng.randint(0, cfg.hold_jitter_ms)
            delay_add = self._rng.randint(0, cfg.delay_jitter_ms)
            hold = max(cfg.min_hold_ms, int(pulse.hold_ms) - hold_cut)
            delay = int(pulse.delay_ms) + delay_add
            jittered.append(KeyPulse(key=pulse.key, delay_ms=delay, hold_ms=hold))
        return replace(command, pulses=tuple(jittered))


__all__ = [
    "PULSE_HOLD_JITTER_MS",
    "PULSE_DELAY_JITTER_MS",
    "MIN_PULSE_HOLD_MS",
    "HumanizeConfig",
    "DEFAULT_HUMANIZE_CONFIG",
    "HumanizeModifier",
]
