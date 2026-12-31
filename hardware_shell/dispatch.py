"""hardware_shell.dispatch：**所有出站 `ShellCommand` 的唯一出口**。

为什么必须有唯一出口：守卫上限（`0 < guard <= CHARGE_GUARD_CEIL_MS`）如果只在"某个调用点"
校验，就等于没有；只要有一条路径绕过它，上层就能靠"把键标成豁免"按住任意久。
因此约定（写死在 `docs/ARCHITECTURE_V2.md` §5.1）：**任何模块发出的 `ShellCommand` 都必须
经 `emit_command()`**，禁止直接调 `sender.send()`。

失败策略（不重试、不改值、不夹取）：
`validate_hold_guard()` 抛 `HoldGuardError` 时，原指令**直接丢弃**，改为发送一条
`release_all=True` 的降级指令——先松开所有键再让人看日志，比"带着越权守卫继续按住"安全得多。

两处容易出人命的细节（本模块负责，不允许调用方各自发挥）：

1. **降级指令的 `cmd_id` 必须由调用方单调发号**。早期实现用 `command.cmd_id + 1`，
   这会与上一条真实指令撞号：安全壳按 `cmd_id` 幂等去重，撞号的后果是**降级指令本身被当成
   重复而丢弃**，也就是"该松手的时候什么也没发生"——这是最坏的一种失败。
   现在默认使用进程级 `default_degrade_allocator`（与普通指令计数器完全独立的单调空间），
   也允许调用方注入自己的分配器。
2. **降级指令的时间戳必须是"现在"**，不能抄原指令的 `issued_at`：安全壳与日志都按时间戳做
   去重/排序，继承旧时间戳会让降级动作被排到它本该覆盖的指令之前，排障时也看不出真实发生顺序。

归因不写进契约（`core/contracts.py` 已冻结）：降级指令的 `trigger_source` 仍是 `SW_CMD`，
但 `EmitResult.cause` 会明确标成 `HOLD_GUARD_REJECTED`，并把原指令 `cmd_id` 记进
`fallback_of`——这样"守卫越界降级"与"正常软件指令"在审计上永不混淆。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from core.contracts import ShellCommand, TriggerSource
from core.failcodes import FailCode
from hardware_shell.guard import HoldGuardError, validate_hold_guard

# 降级（全抬键）指令的优先级取顶：任何普通指令都不得压过它。
RELEASE_ALL_PRIORITY = 9_999

DEGRADE_ID_BASE = 1_000_000_000
"""降级指令 `cmd_id` 的默认起点。

刻意取得远高于普通指令空间（从 0 起、每次动作 +1）：即便运行很久也不会从下方撞号；
若调用方的 id 真的涨过这个量级，分配器会自动抬到 `max(自身, 调用方 + 1)`。
"""


class CommandSender(Protocol):
    """安全壳发送端口（串口/固件实现由 hardware 侧提供）。"""

    def send(self, command: ShellCommand) -> None:
        """把一条指令交给硬件层。"""
        ...


class EmitCause(str, Enum):
    """本次发出的归因（审计用；**不**写进冻结契约）。"""

    NORMAL = "normal"
    """原指令通过校验，原样发出。"""

    HOLD_GUARD_REJECTED = "hold_guard_rejected"
    """守卫越界被拒，原指令丢弃，改发 `release_all` 降级指令。"""


class CommandIdAllocator:
    """降级指令的 `cmd_id` 分配器：独立、单调、线程安全。

    可以作为函数直接注入 `fallback_cmd_id=`（实现了 `__call__`）。
    """

    __slots__ = ("_next", "_lock")

    def __init__(self, start: int = DEGRADE_ID_BASE) -> None:
        if int(start) < 0:
            raise ValueError(f"分配器起点不得为负，实际 {start}")
        self._next = int(start)
        self._lock = threading.Lock()

    def __call__(self, command: ShellCommand) -> int:
        """为 `command` 的降级指令分配一个新 id（保证不与它自身的 id 相邻复用）。"""
        with self._lock:
            value = max(self._next, int(command.cmd_id) + 1)
            self._next = value + 1
            return value

    def peek(self) -> int:
        """下一个将被分配的 id（只读，供测试与日志）。"""
        with self._lock:
            return self._next


default_degrade_allocator = CommandIdAllocator()
"""进程级默认分配器：调用方没显式注入时的兜底（仍然是单调独立空间，不是 `cmd_id+1`）。"""


@dataclass(frozen=True, slots=True)
class EmitResult:
    """一次发出的结果（可审计：发的是原指令还是降级指令、为什么）。"""

    sent: ShellCommand
    released: bool
    cause: EmitCause = EmitCause.NORMAL
    fallback_of: int | None = None
    failcode: FailCode | None = None
    reason: str | None = None


def emit_command(
    command: ShellCommand,
    *,
    sender: CommandSender,
    fallback_cmd_id: Callable[[ShellCommand], int] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> EmitResult:
    """校验并发送一条指令；守卫越界则降级为 `release_all`。

    `fallback_cmd_id` 由调用方注入（分配权属于产生指令的那一层）；不注入时用进程级
    `default_degrade_allocator` 单调发号。**不再提供 `cmd_id + 1` 的行为**：那是撞号源头。

    `clock` 只影响降级指令的 `issued_at`（必须是"现在"），便于单测注入假时钟。
    """
    try:
        validate_hold_guard(command)
    except HoldGuardError as exc:
        allocator = fallback_cmd_id or default_degrade_allocator
        fallback = ShellCommand(
            cmd_id=int(allocator(command)),
            priority=RELEASE_ALL_PRIORITY,
            release_all=True,
            trigger_source=TriggerSource.SW_CMD,
            issued_at=float(clock()),
        )
        sender.send(fallback)
        return EmitResult(
            sent=fallback,
            released=True,
            cause=EmitCause.HOLD_GUARD_REJECTED,
            fallback_of=int(command.cmd_id),
            failcode=FailCode.SKILL_TIMEOUT,
            reason=str(exc),
        )
    sender.send(command)
    return EmitResult(sent=command, released=False, cause=EmitCause.NORMAL)


__all__ = [
    "RELEASE_ALL_PRIORITY",
    "DEGRADE_ID_BASE",
    "CommandSender",
    "CommandIdAllocator",
    "default_degrade_allocator",
    "EmitCause",
    "EmitResult",
    "emit_command",
]
