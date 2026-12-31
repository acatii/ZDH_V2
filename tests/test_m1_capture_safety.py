"""M1 安全状态机（L0~L3）单元测试：动作顺序、自动恢复闸门、拉回前台策略。

不涉及任何 Win32 调用：本模块只验证"判定与编排"，实机抢焦点行为不在 capture 层实现。
"""

from __future__ import annotations

from capture.config import SafetyConfig
from capture.safety import (
    ActionKind,
    SafetyLevel,
    SafetyStateMachine,
    Trigger,
)


def _kinds(actions) -> list[ActionKind]:
    return [a.kind for a in actions]


def test_escalation_releases_keys_before_switching_state() -> None:
    """铁律：先全松键、再切状态；顺序颠倒会让松键被自己的状态机过滤掉。"""
    fsm = SafetyStateMachine()
    actions = fsm.raise_trigger(Trigger.FOCUS_LOST, now=10.0)
    assert _kinds(actions)[0] is ActionKind.RELEASE_ALL
    assert _kinds(actions)[1] is ActionKind.SET_LEVEL
    assert actions[0].level is SafetyLevel.L1
    assert fsm.level is SafetyLevel.L1


def test_repeated_trigger_does_not_repeat_release() -> None:
    fsm = SafetyStateMachine()
    fsm.raise_trigger(Trigger.FOCUS_LOST, now=10.0)
    again = fsm.raise_trigger(Trigger.FOCUS_LOST, now=10.2)
    assert again == ()


def test_l1_auto_recovers_after_stable_window() -> None:
    cfg = SafetyConfig(stable_recover_ms=500.0)
    fsm = SafetyStateMachine(config=cfg)
    fsm.raise_trigger(Trigger.HUMAN_INPUT, now=0.0)
    fsm.clear_trigger(Trigger.HUMAN_INPUT, now=1.0)
    assert fsm.tick(1.2) == ()  # 稳定窗口未满
    actions = fsm.tick(1.6)
    assert _kinds(actions) == [ActionKind.SET_LEVEL]
    assert actions[0].level is SafetyLevel.L0
    assert fsm.level is SafetyLevel.L0


def test_l2_never_auto_recovers() -> None:
    """硬暂停必须人工确认：这是防止误操作的闸门，不是遗漏。"""
    fsm = SafetyStateMachine()
    fsm.raise_trigger(Trigger.ESC_PRESSED, now=0.0)
    fsm.clear_trigger(Trigger.ESC_PRESSED, now=1.0)
    assert fsm.tick(100.0) == ()
    assert fsm.level is SafetyLevel.L2
    actions = fsm.manual_reset(101.0)
    assert actions[-1].level is SafetyLevel.L0
    assert fsm.level is SafetyLevel.L0


def test_manual_reset_on_l0_is_noop() -> None:
    fsm = SafetyStateMachine()
    assert fsm.manual_reset(1.0) == ()


def test_black_screen_escalates_to_l2_after_hold() -> None:
    cfg = SafetyConfig(black_to_hard_ms=3000.0)
    fsm = SafetyStateMachine(config=cfg)
    fsm.raise_trigger(Trigger.BLACK_SCREEN, now=0.0)
    assert fsm.tick(1.0) == ()  # 仍是 L1
    actions = fsm.tick(3.5)
    assert _kinds(actions)[0] is ActionKind.RELEASE_ALL
    assert actions[0].level is SafetyLevel.L2


def test_multiple_triggers_take_the_strictest_level() -> None:
    fsm = SafetyStateMachine()
    fsm.raise_trigger(Trigger.FOCUS_LOST, now=0.0)
    actions = fsm.raise_trigger(Trigger.HANG, now=0.1)
    assert actions[0].kind is ActionKind.RELEASE_ALL
    assert actions[0].level is SafetyLevel.L3


def test_refocus_is_never_requested_by_default() -> None:
    """默认绝不强抢焦点：无论失焦多久都不产生 REQUEST_REFOCUS。"""
    fsm = SafetyStateMachine()
    fsm.raise_trigger(Trigger.FOCUS_LOST, now=0.0)
    for t in (5.0, 30.0, 120.0):
        actions = fsm.tick(t)
        assert ActionKind.REQUEST_REFOCUS not in _kinds(actions)


def test_refocus_respects_delay_cooldown_and_max_attempts() -> None:
    cfg = SafetyConfig(
        allow_refocus_foreground=True,
        refocus_after_ms=3000.0,
        refocus_cooldown_ms=60000.0,
        refocus_max_attempts=2,
    )
    fsm = SafetyStateMachine(config=cfg)
    fsm.raise_trigger(Trigger.FOCUS_LOST, now=0.0)
    assert fsm.tick(1.0) == ()  # 未到 3s
    first = fsm.tick(3.5)
    assert _kinds(first) == [ActionKind.REQUEST_REFOCUS]
    assert fsm.tick(10.0) == ()  # 冷却未到
    second = fsm.tick(70.0)
    assert _kinds(second) == [ActionKind.REQUEST_REFOCUS]
    assert fsm.tick(140.0) == ()  # 已达尝试上限
    assert fsm.snapshot().refocus_attempts == 2


def test_apply_aligns_trigger_set() -> None:
    fsm = SafetyStateMachine()
    fsm.apply([Trigger.FOCUS_LOST, Trigger.BLACK_SCREEN], now=0.0)
    assert {t for t, _ in fsm.snapshot().active} == {Trigger.FOCUS_LOST, Trigger.BLACK_SCREEN}
    fsm.apply([Trigger.BLACK_SCREEN], now=5.0)
    active = {t for t, _ in fsm.snapshot().active}
    assert active == {Trigger.BLACK_SCREEN}


def test_force_release_keeps_level() -> None:
    fsm = SafetyStateMachine()
    actions = fsm.force_release(1.0, reason="exit")
    assert _kinds(actions) == [ActionKind.RELEASE_ALL]
    assert fsm.level is SafetyLevel.L0


def test_safety_config_rejects_bad_values() -> None:
    import pytest

    with pytest.raises(ValueError):
        SafetyConfig(human_input_window_ms=0)
    with pytest.raises(ValueError):
        SafetyConfig(refocus_max_attempts=-1)
