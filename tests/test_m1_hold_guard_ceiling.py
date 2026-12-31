"""S1 回归：`max_hold_guard_ms` 的数值上限（CHARGE_GUARD_CEIL_MS）守卫。

这些用例锁的是“边界层数值校验”，与 `tests/test_m0_contracts.py` 里的**结构**校验互补：
`core` 不做数值上限（不允许 import config），数值上限由 `hardware_shell.guard` 负责。
"""

from __future__ import annotations

import pytest

from config.timing import CHARGE_GUARD_CEIL_MS, DEFAULT_MAX_HOLD_GUARD_MS
from core.contracts import ShellCommand
from hardware_shell.guard import HoldGuardError, plan_hold_guard, validate_hold_guard


def _charge_command(guard_ms: int) -> ShellCommand:
    """一条合法的 charge 指令（结构校验已由 core 保证）。"""
    return ShellCommand(
        cmd_id=1,
        priority=10,
        desired_holds=("skill",),
        charge_keys=("skill",),
        hold_exempt_keys=("skill",),
        max_hold_guard_ms=guard_ms,
    )


def test_guard_at_ceiling_is_accepted() -> None:
    assert validate_hold_guard(_charge_command(CHARGE_GUARD_CEIL_MS)) == CHARGE_GUARD_CEIL_MS


def test_guard_one_ms_over_ceiling_is_rejected() -> None:
    """反例：3001ms 必须被拒，不能静默夹到 3000。"""
    with pytest.raises(HoldGuardError):
        validate_hold_guard(_charge_command(CHARGE_GUARD_CEIL_MS + 1))


def test_guard_zero_allowed_only_without_exemption() -> None:
    assert validate_hold_guard(ShellCommand(cmd_id=1, priority=1)) == 0
    # 带豁免但 guard=0 的情况在 core 结构校验阶段就已经构造失败
    with pytest.raises(ValueError):
        ShellCommand(
            cmd_id=1,
            priority=1,
            desired_holds=("skill",),
            charge_keys=("skill",),
            hold_exempt_keys=("skill",),
        )


def test_negative_guard_is_rejected() -> None:
    with pytest.raises(ValueError):
        ShellCommand(cmd_id=1, priority=1, max_hold_guard_ms=-1)


def test_plan_hold_guard_never_below_default() -> None:
    assert plan_hold_guard(300, 100) == DEFAULT_MAX_HOLD_GUARD_MS
    assert plan_hold_guard(1800, 200) == 2000


def test_plan_hold_guard_refuses_to_exceed_ceiling() -> None:
    """需求超过上限时必须报错（要求拆段），而不是偷偷降低上限把蓄力截断。"""
    with pytest.raises(HoldGuardError):
        plan_hold_guard(CHARGE_GUARD_CEIL_MS, 500)
