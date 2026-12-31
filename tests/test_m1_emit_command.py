"""M1.5：`hardware_shell.dispatch.emit_command()` —— 所有出站指令的唯一出口。"""

from __future__ import annotations

from config.timing import CHARGE_GUARD_CEIL_MS
from core.contracts import ShellCommand
from core.failcodes import FailCode
from hardware_shell.dispatch import RELEASE_ALL_PRIORITY, emit_command


class _Sender:
    """记录被真正发出的指令。"""

    def __init__(self) -> None:
        self.sent: list[ShellCommand] = []

    def send(self, command: ShellCommand) -> None:
        self.sent.append(command)


def _charge(guard_ms: int, cmd_id: int = 41) -> ShellCommand:
    return ShellCommand(
        cmd_id=cmd_id,
        priority=5,
        desired_holds=("skill",),
        charge_keys=("skill",),
        hold_exempt_keys=("skill",),
        max_hold_guard_ms=guard_ms,
    )


def test_legal_command_is_sent_unchanged() -> None:
    sender = _Sender()
    command = _charge(CHARGE_GUARD_CEIL_MS)
    result = emit_command(command, sender=sender)
    assert result.released is False
    assert result.failcode is None
    assert sender.sent == [command]


def test_over_ceiling_charge_degrades_to_release_all() -> None:
    sender = _Sender()
    result = emit_command(_charge(CHARGE_GUARD_CEIL_MS + 1), sender=sender, fallback_cmd_id=lambda cmd: 9001)

    assert result.released is True
    assert result.failcode is FailCode.SKILL_TIMEOUT
    assert result.reason
    # 原指令必须被丢弃：只发出降级指令，绝不“夹到 3000 再发”
    assert len(sender.sent) == 1
    fallback = sender.sent[0]
    assert fallback.release_all is True
    assert fallback.priority == RELEASE_ALL_PRIORITY
    assert fallback.cmd_id == 9001
    assert fallback.desired_holds == ()
    assert fallback.pulses == ()
    assert fallback.charge_keys == ()
    assert fallback.hold_exempt_keys == ()


def test_plain_command_without_guard_passes_through() -> None:
    sender = _Sender()
    command = ShellCommand(cmd_id=7, priority=1, desired_holds=("right",))
    result = emit_command(command, sender=sender)
    assert result.released is False
    assert sender.sent == [command]


def test_fallback_uses_injected_id_allocator() -> None:
    sender = _Sender()
    emit_command(_charge(CHARGE_GUARD_CEIL_MS + 1, cmd_id=100), sender=sender, fallback_cmd_id=lambda cmd: cmd.cmd_id + 500)
    assert sender.sent[0].cmd_id == 600
