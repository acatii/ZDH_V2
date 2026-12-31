"""hardware_shell.guard：按键守卫（Longest-Hold）的**数值上限**校验。

为什么要单独一层：`core` 按架构只允许依赖标准库，因此 `ShellCommand` 只能做**结构**校验
（谁是谁的子集、release_all 是否全空），做不了“guard 不得超过 3000ms”这种读配置的判定。
真正能读到 `config.timing.CHARGE_GUARD_CEIL_MS` 的边界就是这里——安全壳入口。

两条不变式（`docs/ARCHITECTURE_V2.md` §5.1）在这里被强制执行：
    guard >= expect_hold_ms + charge_grace_ms      # 合法蓄力不被误杀
    guard <= CHARGE_GUARD_CEIL_MS                  # 不得越过固件单键硬上限
"""

from __future__ import annotations

from config.timing import CHARGE_GUARD_CEIL_MS, DEFAULT_MAX_HOLD_GUARD_MS, FW_KEY_HARD_MAX_MS
from core.contracts import ShellCommand


class HoldGuardError(ValueError):
    """守卫窗口非法（越界、无法满足、或与 charge 语义矛盾）。"""


def validate_hold_guard(command: ShellCommand) -> int:
    """校验一条指令的 `max_hold_guard_ms`，通过则返回该值，越界抛 `HoldGuardError`。

    规则（任一违反即拒绝，绝不静默夹取）：
    - 负数非法；
    - `0` 表示"未声明 guard"，仅当本指令没有 `hold_exempt_keys` 时允许；
    - `> 0` 时必须 `<= CHARGE_GUARD_CEIL_MS`（软上限）且 `<= FW_KEY_HARD_MAX_MS`（固件硬上限）。
    """
    guard = int(command.max_hold_guard_ms)
    if guard < 0:
        raise HoldGuardError(f"max_hold_guard_ms 不得为负: {guard}")
    if guard == 0:
        if command.hold_exempt_keys:
            raise HoldGuardError(
                "hold_exempt_keys 非空时必须显式给非零 guard（0 表示未声明，豁免无从判定）"
            )
        return 0
    if guard > CHARGE_GUARD_CEIL_MS:
        raise HoldGuardError(
            f"max_hold_guard_ms={guard} 超过 charge 守卫上限 {CHARGE_GUARD_CEIL_MS}ms"
            f"（固件单键硬上限 {FW_KEY_HARD_MAX_MS}ms，不可上调）"
        )
    return guard


def plan_hold_guard(expect_hold_ms: int | float, charge_grace_ms: int | float) -> int:
    """按“预期按住时长 + 释放宽限”算出合法 guard，并夹到 `[DEFAULT, CEIL]`。

    - 需求超过 `CHARGE_GUARD_CEIL_MS` 时**抛错而不是截断**：截断会让合法蓄力被误杀，
      正确做法是把动作拆段（由 skills 侧决定），不是偷偷降低上限；
    - 需求小于默认值时用默认值，保证普通按住也有守卫。
    """
    need = float(expect_hold_ms) + float(charge_grace_ms)
    if need < 0:
        raise HoldGuardError(f"guard 需求不得为负: {need}")
    if need > CHARGE_GUARD_CEIL_MS:
        raise HoldGuardError(
            f"guard 需求 {need:.0f}ms 超过上限 {CHARGE_GUARD_CEIL_MS}ms："
            "请拆分蓄力动作，不要上调硬上限"
        )
    return max(DEFAULT_MAX_HOLD_GUARD_MS, int(round(need)))


__all__ = ["HoldGuardError", "validate_hold_guard", "plan_hold_guard"]
