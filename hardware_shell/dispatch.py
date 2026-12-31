"""hardware_shell.dispatch：**所有出站 `ShellCommand` 的唯一出口**。

为什么必须有唯一出口：守卫上限（`0 < guard <= CHARGE_GUARD_CEIL_MS`）如果只在"某个调用点"
校验，就等于没有；只要有一条路径绕过它，上层就能靠"把键标成豁免"按住任意久。
因此约定（写死在 `docs/ARCHITECTURE_V2.md` §5.1）：**任何模块发出的 `ShellCommand` 都必须
经 `emit_command()`**，禁止直接调 `sender.send()`。

失败策略（不重试、不改值、不夹取）：
`validate_hold_guard()` 抛 `HoldGuardError` 时，原指令**直接丢弃**，改为发送一条
`release_all=True` 的降级指令——先松开所有键再让人看日志，比"带着越权守卫继续按住"安全得多。
降级指令记录 `FailCode.SKILL_TIMEOUT`（蓄力请求超出可执行时长）作为归因，不新增枚举值（不动冻结契约）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol

from core.contracts import ShellCommand, TriggerSource
from core.failcodes import FailCode
from hardware_shell.guard import HoldGuardError, validate_hold_guard

# 降级（全抬键）指令的优先级取顶：任何普通指令都不得压过它。
RELEASE_ALL_PRIORITY = 9_999


class CommandSender(Protocol):
    """安全壳发送端口（串口/固件实现由 hardware 侧提供）。"""

    def send(self, command: ShellCommand) -> None:
        """把一条指令交给硬件层。"""
        ...


@dataclass(frozen=True, slots=True)
class EmitResult:
    """一次发出的结果（可审计：发的是原指令还是降级指令、为什么）。"""

    sent: ShellCommand
    released: bool
    failcode: FailCode | None = None
    reason: str | None = None


def _next_cmd_id(command: ShellCommand) -> int:
    """默认降级指令 id：原 id + 1（同一 id 会被安全壳判为重复而丢弃，不能复用）。"""
    return command.cmd_id + 1


def emit_command(
    command: ShellCommand,
    *,
    sender: CommandSender,
    fallback_cmd_id: Callable[[ShellCommand], int] = _next_cmd_id,
) -> EmitResult:
    """校验并发送一条指令；守卫越界则降级为 `release_all`。

    `fallback_cmd_id` 由调用方注入，是因为 `cmd_id` 的分配权属于产生指令的那一层；
    默认值（原 id+1）只用于单进程简单场景。
    """
    try:
        validate_hold_guard(command)
    except HoldGuardError as exc:
        fallback = ShellCommand(
            cmd_id=int(fallback_cmd_id(command)),
            priority=RELEASE_ALL_PRIORITY,
            release_all=True,
            trigger_source=TriggerSource.SW_CMD,
            issued_at=command.issued_at,
        )
        sender.send(fallback)
        return EmitResult(
            sent=fallback,
            released=True,
            failcode=FailCode.SKILL_TIMEOUT,
            reason=str(exc),
        )
    sender.send(command)
    return EmitResult(sent=command, released=False)


__all__ = ["RELEASE_ALL_PRIORITY", "CommandSender", "EmitResult", "emit_command"]
