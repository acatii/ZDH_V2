"""M2 拟人化：种子可复现 / 单调不提速 / 安全路径一字不动。

这三条是“拟人化不得引入风险”的全部可验证内容；任何一条破防，都会让回放无法复现
或者让安全指令被抖动拖慢。
"""

from __future__ import annotations

import pytest

from core.contracts import KeyPulse, ShellCommand, TriggerSource
from core.random_source import RandomSource
from humanize.modifier import (
    MIN_PULSE_HOLD_MS,
    HumanizeConfig,
    HumanizeModifier,
)


def _command(*pulses: KeyPulse, holds: tuple[str, ...] = ()) -> ShellCommand:
    return ShellCommand(
        cmd_id=42,
        priority=200,
        desired_holds=holds,
        pulses=pulses,
        issued_at=1.0,
    )


def test_same_seed_reproduces_identical_jitter() -> None:
    def run(seed: int) -> tuple[tuple[int, int], ...]:
        modifier = HumanizeModifier(RandomSource(seed))
        out = modifier.apply(
            _command(KeyPulse("attack", delay_ms=0, hold_ms=60), KeyPulse("attack", hold_ms=60))
        )
        return tuple((pulse.delay_ms, pulse.hold_ms) for pulse in out.pulses)

    assert run(7) == run(7)
    assert run(7) != run(8)


def test_jitter_never_makes_the_robot_faster() -> None:
    """单调不提速：起手只能更晚、保持只能更短（这条是因果上的速度上界）。"""
    for seed in range(20):
        modifier = HumanizeModifier(RandomSource(seed))
        command = _command(KeyPulse("jump", delay_ms=10, hold_ms=40))
        out = modifier.apply(command)
        original = command.pulses[0]
        jittered = out.pulses[0]
        assert jittered.delay_ms >= original.delay_ms
        assert jittered.hold_ms <= original.hold_ms
        assert jittered.hold_ms >= MIN_PULSE_HOLD_MS


def test_pulse_hold_never_collapses_to_zero() -> None:
    """保持时长压到 0 等于“没按”，会丢掉整次点按，因此有硬下限。"""
    modifier = HumanizeModifier(
        RandomSource(3), HumanizeConfig(hold_jitter_ms=1000, delay_jitter_ms=0, min_hold_ms=7)
    )
    out = modifier.apply(_command(KeyPulse("attack", hold_ms=8)))
    assert out.pulses[0].hold_ms == 7


def test_safety_path_is_passed_through_without_drawing_random() -> None:
    rng = RandomSource(5)
    modifier = HumanizeModifier(rng)
    command = _command(KeyPulse("attack", hold_ms=60))
    assert modifier.apply(command, safety=True) is command
    assert rng.draws == 0, "安全路径不得消耗随机数，否则随机序列会随安全事件漂移"


def test_release_all_is_passed_through_even_without_safety_flag() -> None:
    rng = RandomSource(5)
    modifier = HumanizeModifier(rng)
    panic = ShellCommand(
        cmd_id=7, priority=9_999, release_all=True, trigger_source=TriggerSource.ESTOP_PIN
    )
    assert modifier.apply(panic) is panic
    assert rng.draws == 0


def test_command_without_pulses_is_untouched() -> None:
    rng = RandomSource(5)
    modifier = HumanizeModifier(rng)
    hold = _command(holds=("right",))
    assert modifier.apply(hold) is hold
    assert rng.draws == 0, "没有点按就没有抖动，也不该白抽随机数"
    assert hold.cmd_id == 42 and hold.desired_holds == ("right",)


def test_humanize_keeps_command_identity_metadata() -> None:
    modifier = HumanizeModifier(RandomSource(11))
    command = _command(KeyPulse("attack", hold_ms=60))
    out = modifier.apply(command)
    assert out.cmd_id == command.cmd_id
    assert out.priority == command.priority
    assert out.issued_at == command.issued_at
    assert out.desired_holds == command.desired_holds


def test_config_rejects_negative_values() -> None:
    with pytest.raises(ValueError):
        HumanizeConfig(hold_jitter_ms=-1)
    with pytest.raises(ValueError):
        HumanizeConfig(delay_jitter_ms=-1)
    with pytest.raises(ValueError):
        HumanizeConfig(min_hold_ms=0)
