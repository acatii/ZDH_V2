"""M2：`emit_command()` 降级路径的两处安全修正回归。

修的是什么（原实现的失败表现）：
1. 降级 `release_all` 的 `cmd_id` 曾用 `command.cmd_id + 1`。安全壳按 `cmd_id` 幂等去重，
   一旦这个号与上一条真实指令相同，**降级指令本身会被当成重复丢弃**——也就是"该松手时
   什么都没发生"。现在必须由调用方单调发号，且不与原指令 id 相邻复用。
2. 降级指令的时间戳曾抄原指令的 `issued_at`。安全壳与日志都按时间戳做去重/排序，
   继承旧时间会把降级动作排到它本该覆盖的指令之前。现在必须是"现在"。
3. 降级的原因只记了 `FailCode.SKILL_TIMEOUT`，与普通软件指令无法区分。现在补
   `EmitCause` + `fallback_of`，审计上一眼能看出"这是守卫越界降级"。
"""

from __future__ import annotations

import threading

import pytest

from config.timing import CHARGE_GUARD_CEIL_MS
from core.contracts import ShellCommand, TriggerSource
from core.failcodes import FailCode
from hardware_shell.dispatch import (
    DEGRADE_ID_BASE,
    RELEASE_ALL_PRIORITY,
    CommandIdAllocator,
    EmitCause,
    emit_command,
)


class _Sender:
    """记录被真正发出的指令。"""

    def __init__(self) -> None:
        self.sent: list[ShellCommand] = []

    def send(self, command: ShellCommand) -> None:
        self.sent.append(command)


class _Clock:
    """可注入的假时钟（秒）。"""

    def __init__(self, value: float = 1234.5) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def _charge(cmd_id: int, guard_ms: int = CHARGE_GUARD_CEIL_MS + 1) -> ShellCommand:
    return ShellCommand(
        cmd_id=cmd_id,
        priority=5,
        desired_holds=("skill",),
        charge_keys=("skill",),
        hold_exempt_keys=("skill",),
        max_hold_guard_ms=guard_ms,
        issued_at=1.0,
    )


# ---------------------------------------------------------------------------- cmd_id 发号


def test_degrade_id_comes_from_injected_monotonic_allocator() -> None:
    """降级 id 必须由注入的分配器给出，而不是原指令 id + 1。"""
    sender = _Sender()
    allocator = CommandIdAllocator(start=5000)
    command = _charge(41)

    result = emit_command(command, sender=sender, fallback_cmd_id=allocator)

    assert result.released is True
    assert sender.sent[0].cmd_id == 5000
    assert sender.sent[0].cmd_id != command.cmd_id + 1


def test_repeated_degradations_get_distinct_increasing_ids() -> None:
    """同一条指令连续两次越界降级不得撞号（撞号 = 第二次降级被安全壳丢弃）。"""
    sender = _Sender()
    allocator = CommandIdAllocator(start=700)
    command = _charge(9)

    emit_command(command, sender=sender, fallback_cmd_id=allocator)
    emit_command(command, sender=sender, fallback_cmd_id=allocator)

    first, second = sender.sent[0].cmd_id, sender.sent[1].cmd_id
    assert first == 700
    assert second == 701
    assert first != second


def test_default_allocator_is_independent_of_command_id_space() -> None:
    """不注入分配器时也绝不用 `cmd_id + 1`：默认走进程级独立空间。"""
    sender = _Sender()
    command = _charge(3)
    emit_command(command, sender=sender)
    fallback = sender.sent[0]
    assert fallback.cmd_id >= DEGRADE_ID_BASE
    assert fallback.cmd_id != command.cmd_id + 1


def test_allocator_never_goes_backwards_if_caller_ids_are_huge() -> None:
    """调用方 id 超过分配器起点时，分配器自动抬到 `调用方 + 1` 之上，仍不撞号。"""
    allocator = CommandIdAllocator(start=10)
    value = allocator(_charge(DEGRADE_ID_BASE + 5))
    assert value == DEGRADE_ID_BASE + 6
    assert allocator(_charge(0)) == DEGRADE_ID_BASE + 7


# ---------------------------------------------------------------------------- 时间戳与归因


def test_degrade_timestamp_is_now_not_inherited() -> None:
    """降级指令的 `issued_at` 必须取当前时钟，不能抄原指令的旧时间戳。"""
    sender = _Sender()
    clock = _Clock(9876.5)
    command = _charge(11)

    result = emit_command(
        command, sender=sender, fallback_cmd_id=CommandIdAllocator(), clock=clock
    )
    assert result.sent.issued_at == 9876.5
    assert result.sent.issued_at != command.issued_at


def test_guard_rejection_is_attributed_separately_from_normal_command() -> None:
    """守卫越界降级必须带独立原因码，不能与普通 `SW_CMD` 混淆。"""
    sender = _Sender()

    rejected = emit_command(_charge(21), sender=sender, fallback_cmd_id=CommandIdAllocator())
    assert rejected.cause is EmitCause.HOLD_GUARD_REJECTED
    assert rejected.released is True
    assert rejected.fallback_of == 21
    assert rejected.failcode is FailCode.SKILL_TIMEOUT
    assert rejected.reason  # 越界细节保留在 reason 里，排障不必翻代码

    legal = ShellCommand(cmd_id=22, priority=5, desired_holds=("right",))
    passed = emit_command(legal, sender=sender)
    assert passed.cause is EmitCause.NORMAL
    assert passed.released is False
    assert passed.fallback_of is None
    assert passed.sent is legal


def test_allocator_rejects_negative_start() -> None:
    """起点为负会在第一次降级时给出非法 id（安全壳按 id 幂等去重），必须构造期就拒绝。"""
    with pytest.raises(ValueError):
        CommandIdAllocator(start=-1)


def test_normal_command_does_not_consume_a_degrade_id() -> None:
    """正常指令不得占用降级号空间：否则降级号会随正常运行悄悄推进，日志无法对齐。"""
    allocator = CommandIdAllocator(start=4000)
    sender = _Sender()
    legal = ShellCommand(cmd_id=1, priority=5, desired_holds=("right",))

    passed = emit_command(legal, sender=sender, fallback_cmd_id=allocator)
    assert passed.cause is EmitCause.NORMAL
    assert allocator.peek() == 4000, "正常路径不应推进降级分配器"
    assert sender.sent == [legal]

    # 之后真的发生越界，仍然从起点发号：证明正常路径没偷偷占号
    emit_command(_charge(2), sender=sender, fallback_cmd_id=allocator)
    assert sender.sent[-1].cmd_id == 4000


def test_concurrent_degradation_never_collides() -> None:
    """并发降级必须不撞号：撞号就意味着「该松手时什么也没发生」，且只在压力下暴露。"""
    allocator = CommandIdAllocator(start=10_000)
    command = _charge(7)
    allocated: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        local = [allocator(command) for _ in range(50)]
        with lock:
            allocated.extend(local)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(allocated) == 400
    assert len(set(allocated)) == 400, "并发分配出现重复 id"
    assert min(allocated) >= 10_000


def test_degraded_command_payload_is_always_clean_release() -> None:
    """降级指令本体必须是一条"干净"的全松：四个键字段全空、优先级取顶。"""
    sender = _Sender()
    result = emit_command(_charge(31), sender=sender, fallback_cmd_id=CommandIdAllocator())
    fallback = result.sent
    assert fallback.release_all is True
    assert fallback.priority == RELEASE_ALL_PRIORITY
    assert fallback.desired_holds == ()
    assert fallback.pulses == ()
    assert fallback.charge_keys == ()
    assert fallback.hold_exempt_keys == ()
    assert fallback.trigger_source == TriggerSource.SW_CMD
