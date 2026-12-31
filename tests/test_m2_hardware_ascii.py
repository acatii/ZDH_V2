"""M2：ASCII 安全壳与固件 1.3.1 仿真的闭环回归（无硬件）。

覆盖的是**线上语义**，不是实现细节：
1. 影子态差分（同一条 hold 不重复 `D:`；松开才 `U:`）；
2. `release_all` 一定发 `R` 且清空影子态，之后重新 `D:`；
3. `P:` 脉冲按固件区间钳位，到期由固件自释放；
4. 非法键名在**编码期**整条拒绝，绝不让固件回 `E:key` 造成 host 静默失步；
5. 心跳持续刷新 400ms 看门狗；心跳空窗后 host 必须自己认定"固件已全松"；
6. 退出必发 `R`（这是唯一能防止"关掉程序后键还按着"的路径）；
7. host 侧 Longest-Hold（固件 1.3.1 没有单键上限，见文档 §11.5）；
8. `DIAG` 的 `fw_wd` 是锁存位不是触发次数——不许当计数器用。
"""

from __future__ import annotations

import pytest

from core.contracts import KeyPulse, ShellCommand
from hardware_shell.ascii_protocol import AsciiProtoError, clamp_pulse_ms, parse_diag
from hardware_shell.shell import AsciiShell, ShellConfig
from hardware_shell.transport import MockFirmwareTransport


class Clock:
    """可手动推进的单调时钟（秒）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, ms: float) -> None:
        self.t += ms / 1000.0


def _shell(clock: Clock, **cfg_kwargs: object) -> tuple[AsciiShell, MockFirmwareTransport]:
    """构造"零间隔、不 sleep、不起线程"的壳，让每条断言都可复现。"""
    kwargs: dict[str, object] = {"min_cmd_gap_ms": 0.0}
    kwargs.update(cfg_kwargs)
    mock = MockFirmwareTransport(clock=clock)
    shell = AsciiShell(
        mock,
        ShellConfig(**kwargs),  # type: ignore[arg-type]
        clock=clock,
        sleep=lambda _s: None,
        autostart=False,
    )
    return shell, mock


def _pump(shell: AsciiShell, clock: Clock, *, times: int = 1, step_ms: float = 10.0) -> None:
    """推进若干轮；每轮都前进时钟，模拟真实的 60Hz 附近调度。"""
    for _ in range(times):
        clock.advance(step_ms)
        shell.pump()


def _hold(cmd_id: int, *keys: str, guard_ms: int = 0) -> ShellCommand:
    return ShellCommand(
        cmd_id=cmd_id, priority=5, desired_holds=tuple(keys), max_hold_guard_ms=guard_ms
    )


def _release(cmd_id: int) -> ShellCommand:
    return ShellCommand(cmd_id=cmd_id, priority=9999, release_all=True)


# ---------------------------------------------------------------------------- 影子态差分


def test_hold_diff_is_sent_once_and_released_with_up() -> None:
    """同一条 hold 重复下发不得重复 `D:`（否则串口被无意义字节灌满）；松开才发 `U:`。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(_hold(1, "right"))
    _pump(shell, clock)
    assert mock.received == ["D:right"]
    assert mock.held == frozenset({"right"})

    shell.send(_hold(2, "right"))
    _pump(shell, clock)
    assert mock.received.count("D:right") == 1  # 影子态命中，不重发

    shell.send(_hold(3))
    _pump(shell, clock)
    assert mock.received[-1] == "U:right"
    assert mock.held == frozenset()


def test_release_all_command_clears_shadow_and_resends_down() -> None:
    """`release_all` 指令发 `R`、清影子态；下一次 hold 必须重新 `D:`。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(_hold(1, "right"))
    _pump(shell, clock)
    shell.send(_release(2))
    _pump(shell, clock)
    assert "R" in mock.received
    assert mock.held == frozenset()
    assert shell.held_keys == ()

    shell.send(_hold(3, "right"))
    _pump(shell, clock)
    assert mock.received.count("D:right") == 2

    # `OK:R` 是固件唯一的 ack：必须归因回刚才那条 release 指令的 cmd_id
    feedbacks = shell.drain_feedback()
    assert any(fb.acked and fb.cmd_id == 2 for fb in feedbacks)


def test_key_swap_releases_before_pressing() -> None:
    """换向（left→right）必须先 `U:` 再 `D:`，不允许两个方向键同时按着。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(_hold(1, "left"))
    _pump(shell, clock)
    shell.send(_hold(2, "right"))
    _pump(shell, clock)
    assert mock.received[-2:] == ["U:left", "D:right"]
    assert mock.held == frozenset({"right"})


def test_invalid_key_is_rejected_atomically() -> None:
    """非法键名：整条指令拒发、影子态不变、固件一条脏行都没收到。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(_hold(1, "not_a_key"))
    _pump(shell, clock)

    assert not [line for line in mock.received if line.startswith(("D:", "U:"))]
    assert mock.rejected == []  # 固件侧从未看到非法键
    assert shell.held_keys == ()
    health = shell.health()
    assert health.rejected_command_count == 1
    assert any("reject:" in alert for alert in health.alerts)


def test_partial_command_never_half_sent() -> None:
    """一条指令里有一个键非法 → 整条拒发，合法的那个也不许发出去。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(_hold(1, "right", "bogus_name"))
    _pump(shell, clock)

    assert not [line for line in mock.received if line.startswith("D:")]
    assert shell.held_keys == ()


# ---------------------------------------------------------------------------- 脉冲


def test_pulse_is_clamped_to_firmware_range() -> None:
    """`P:` 时长按固件 10~1500ms 钳位，且钳位必须在 host 侧留痕。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(
        ShellCommand(
            cmd_id=1,
            priority=5,
            pulses=(KeyPulse(key="jump", hold_ms=5000), KeyPulse(key="space", hold_ms=1)),
        )
    )
    _pump(shell, clock)

    assert "P:jump:1500" in mock.received
    assert "P:space:10" in mock.received
    health = shell.health()
    assert health.pulse_clamped_count == 2
    assert any("pulse_clamped" in alert for alert in health.alerts)


def test_pulse_expires_by_firmware_not_by_host() -> None:
    """脉冲到期由固件自释放：host 不需要（也不应该）再补一条 `U:`。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(ShellCommand(cmd_id=1, priority=5, pulses=(KeyPulse(key="jump", hold_ms=100),)))
    _pump(shell, clock)
    assert mock.held == frozenset({"jump"})

    _pump(shell, clock, times=15, step_ms=10)
    assert mock.held == frozenset()
    assert not [line for line in mock.received if line.startswith("U:")]


def test_delayed_pulse_is_scheduled_on_host() -> None:
    """固件 `P:` 没有 delay 字段，`delay_ms > 0` 的脉冲只能由 host 等到点再发。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(
        ShellCommand(
            cmd_id=1, priority=5, pulses=(KeyPulse(key="jump", delay_ms=100, hold_ms=50),)
        )
    )
    _pump(shell, clock)
    assert not [line for line in mock.received if line.startswith("P:")]

    _pump(shell, clock, times=12, step_ms=10)
    assert "P:jump:50" in mock.received


# ---------------------------------------------------------------------------- 心跳 / 看门狗


def test_heartbeat_keeps_firmware_watchdog_quiet() -> None:
    """100ms 心跳 vs 400ms 看门狗：跑 400ms 不许触发任何一次全释放。"""
    clock = Clock()
    shell, mock = _shell(clock)

    _pump(shell, clock, times=40, step_ms=10)
    assert mock.watchdog_trips == 0
    assert mock.held == frozenset()
    # 400ms 内至少发出 3 次心跳（浮点边界不追求第 4 次），关键是看门狗一次都没被触发
    assert shell.health().heartbeat_count >= 3


def test_heartbeat_gap_clears_shadow_and_resends_down() -> None:
    """心跳空窗 > 400ms → 固件必然已全松 → host 必须作废影子态并重发 `D:`。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(_hold(1, "right"))
    _pump(shell, clock)
    assert mock.held == frozenset({"right"})

    clock.advance(500)  # 故意不 pump：模拟写线程卡住
    mock.watchdog_latched  # 触发固件侧看门狗判定
    assert mock.held == frozenset()

    _pump(shell, clock, times=2)
    health = shell.health()
    assert health.heartbeat_gap_trips == 1
    assert shell.held_keys == ()
    assert any("watchdog_gap" in alert for alert in health.alerts)

    shell.send(_hold(2, "right"))
    _pump(shell, clock)
    assert mock.received.count("D:right") == 2  # 必须重新按下


# ---------------------------------------------------------------------------- 退出收口


def test_close_always_sends_release_all_before_closing_port() -> None:
    """退出路径必发 `R`（连发 3 次）后才关端口——这是防卡键的最后一道 host 侧保险。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(_hold(1, "right"))
    _pump(shell, clock)
    assert mock.held == frozenset({"right"})

    shell.close()
    assert mock.received.count("R") == 3
    assert mock.held == frozenset()
    assert mock.is_open is False

    shell.close()  # 幂等：不得再写任何东西
    assert mock.received.count("R") == 3


def test_release_all_is_deduplicated_within_window() -> None:
    """500ms 内重复请求全松直接返回（避免安全链路高频抖动刷串口）。"""
    clock = Clock()
    shell, mock = _shell(clock)

    first = shell.release_all("estop")
    assert first is not None and first.acked is True
    before = mock.received.count("R")
    assert shell.release_all("estop") is None
    assert mock.received.count("R") == before


def test_write_failure_marks_link_down_without_raising() -> None:
    """串口写失败只记健康度，绝不把异常抛回 60Hz 安全路径。"""
    clock = Clock()
    shell, mock = _shell(clock)

    mock.fail_write = True
    shell.send(_hold(1, "right"))
    _pump(shell, clock)
    assert shell.health().link_down is True

    mock.fail_write = False
    # 链路恢复要等下一次实际写入（心跳至多 100ms 后），因此按心跳周期推进
    _pump(shell, clock, times=15, step_ms=10)
    assert shell.health().link_down is False


# ---------------------------------------------------------------------------- host 侧 Longest-Hold


def test_host_guard_releases_hold_at_deadline() -> None:
    """固件 1.3.1 没有单键上限：host 自己的 guard 到期必须发 `U:`。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(_hold(1, "right", guard_ms=100))
    _pump(shell, clock)
    assert mock.held == frozenset({"right"})

    _pump(shell, clock, times=12, step_ms=10)
    assert "U:right" in mock.received
    assert mock.held == frozenset()
    assert shell.health().host_guard_trips == 1


def test_default_guard_applies_when_command_declares_zero() -> None:
    """未声明 guard 的普通 hold 走默认上限（1200ms），不允许"无上限按住"。"""
    clock = Clock()
    shell, mock = _shell(clock)

    shell.send(_hold(1, "right"))
    _pump(shell, clock, times=100, step_ms=15)  # 1.5s > 默认 1200ms
    assert shell.health().host_guard_trips >= 1
    assert "right" not in mock.held


def test_reissued_hold_renews_deadline_instead_of_dropping_the_key() -> None:
    """上层每帧重申同一 hold = 还在要这个键：必须续命，不能周期性强松。

    1.3.1 没有 `renew_hold`，等价物就是"重申即续命"。若做成"按下那一刻起算死",
    持续移动会每 1.2s 被松一次再按回来，游戏里表现为角色一顿一顿地走。
    """
    clock = Clock()
    shell, mock = _shell(clock)

    for cmd_id in range(1, 21):  # 20 次重申 × 100ms = 2s，远超 1200ms 默认上限
        shell.send(_hold(cmd_id, "right"))
        _pump(shell, clock, times=10, step_ms=10)

    assert shell.health().host_guard_trips == 0
    assert mock.held == frozenset({"right"})
    assert "U:right" not in mock.received

    # 停止重申后，孤儿 hold 必须在上限内被强松
    _pump(shell, clock, times=90, step_ms=20)
    assert shell.health().host_guard_trips == 1
    assert "right" not in mock.held


# ---------------------------------------------------------------------------- 回包解析


def test_diag_fw_wd_is_a_latch_not_a_counter() -> None:
    """`fw_wd` 是**当前锁存位**：灌一条 `fw_wd=1` 不得被记成"看门狗触发 1 次"。"""
    clock = Clock()
    shell, _mock = _shell(clock)

    shell.feed_reply_line("DIAG fw=1.3.1 hw_estop=0 d2_raw=-1 fw_wd=1 up_ms=12345 pulses=2")
    health = shell.health()
    assert health.fw_version == "1.3.1"
    assert health.uptime_ms == 12345
    assert health.fw_watchdog_latched is True
    assert health.heartbeat_gap_trips == 0  # 计数只能由 host 自己按空窗算
    assert health.last_diag_at is not None


def test_diag_parser_maps_real_firmware_field_names() -> None:
    """字段名必须按固件实际写法（`fw`/`up_ms`/`fw_wd`/`pulses`）解析。"""
    diag = parse_diag("DIAG fw=1.3.1 hw_estop=1 d2_raw=0 fw_wd=0 up_ms=99 pulses=7")
    assert diag.fw_version == "1.3.1"
    assert diag.hw_estop_enabled is True
    assert diag.d2_raw == 0
    assert diag.d2_sampled is True
    assert diag.pulses == 7

    with pytest.raises(AsciiProtoError):
        parse_diag("DIAG fw=1.3.1 up_ms=1")  # 缺字段必须报错，不能瞎猜


def test_version_mismatch_is_flagged() -> None:
    """固件版本与期望不符时必须能在健康度里看到（能力协商的前提）。"""
    clock = Clock()
    shell, _mock = _shell(clock)

    shell.feed_reply_line("V:1.2.0")
    health = shell.health()
    assert health.fw_version == "1.2.0"
    assert health.fw_mismatch is True
    assert any("fw_version" in alert for alert in health.alerts)


def test_firmware_error_is_counted_and_unacked() -> None:
    """`E:pulse_full` 说明脉冲槽满且该键已被固件释放：必须计数并给出未确认回执。"""
    clock = Clock()
    shell, _mock = _shell(clock)

    shell.feed_reply_line("E:pulse_full")
    health = shell.health()
    assert health.pulse_full_count == 1
    assert health.protocol_error_count == 1
    feedbacks = shell.drain_feedback()
    assert feedbacks and feedbacks[-1].acked is False


# ---------------------------------------------------------------------------- 队列


def test_queue_overflow_keeps_release_all() -> None:
    """队列满时优先保 `R`，丢最旧的普通指令（永不丢全松）。"""
    clock = Clock()
    shell, mock = _shell(clock, queue_capacity=2, min_cmd_gap_ms=0.0)

    shell.send(_hold(1, "right"))
    shell.send(_hold(2, "left"))
    shell.send(_release(3))
    assert shell.health().dropped_command_count == 1

    _pump(shell, clock, times=3)
    assert "R" in mock.received
    assert mock.held == frozenset()


def test_pulse_clamp_helper_bounds() -> None:
    """钳位函数本身的边界（固件 10~1500ms）。"""
    assert clamp_pulse_ms(0) == (10, True)
    assert clamp_pulse_ms(9.6) == (10, True)
    assert clamp_pulse_ms(30) == (30, False)
    assert clamp_pulse_ms(1500) == (1500, False)
    assert clamp_pulse_ms(1501) == (1500, True)
