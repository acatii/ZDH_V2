"""ASCII 安全壳：把 `ShellCommand` 变成固件 1.3.1 的文本行，并守住 host 侧的安全兜底。

职责边界（**只有**这些，其余一律不做）：
1. **差分下发**：`ShellCommand.desired_holds` 与影子态对比，只发增量 `D:`/`U:`；
2. **心跳保活**：每 `heartbeat_ms`（默认 100ms）发 `H`，给固件 400ms 看门狗留 4 倍余量；
3. **空闲探测**：每 `diag_poll_ms`（默认 1s）发 `DIAG?`，异步解析，绝不在动作路径上同步等；
4. **host 侧 Longest-Hold**：固件 1.3.1 **没有**单键 `hold_deadline`（见文档 §11.4/§11.5），
   所以"单键硬上限"只能在这里执行：按住到期即 `U:`，并记 `host_guard_trips`；
5. **统一全松**：`release_all()` 连发 3 次 `R`（不看 ACK），`close()` 必发 `R`；
6. **失步自愈**：发现自己超过 `watchdog_ms` 没发任何行 → 固件必然已经全松 → 影子态作废，
   后续指令重新 `D:`（否则会出现"host 以为按着、固件其实早松了"的静默失步）。

刻意**不做**的事（固件不支持，做了就是伪装）：
- 不排队重发单条 `P:` 去模拟 ACK 重试（1.3.1 无 ACK，重发只会延长脉冲）；
- 不发送 `cmd_id`（线上没有这个字段）；`cmd_id` 仅用于 host 侧回执对齐与日志；
- 鼠标能力一律不实现（`Mouse` 只有 `release`，没有任何移动/点击命令）。

线程模型：单写线程 + 有界队列（容量 32），队列满时**优先保留全松**、丢最旧的普通指令；
串口 IO 只在写线程里发生，`send()` 只入队，绝不阻塞调用方（`core` 的 60Hz 闭环不能被串口拖死）。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from config.timing import DEFAULT_MAX_HOLD_GUARD_MS, WATCHDOG_TIMEOUT_SEC
from core.contracts import ShellCommand, ShellFeedback, TriggerSource
from hardware_shell.ascii_protocol import (
    FW_VERSION,
    LINE_DIAG,
    LINE_HEARTBEAT,
    LINE_RELEASE_ALL,
    LINE_VERSION,
    AsciiProtoError,
    DiagFlag,
    Reply,
    ReplyKind,
    canonical_key,
    clamp_pulse_ms,
    line_down,
    line_pulse,
    line_up,
    parse_reply,
)
from hardware_shell.transport import SerialTransport

# ---- 参数默认值（单位写进名字；来源见 docs/CAPTURE_AND_HARDWARE.md §3.5）----
DEFAULT_HEARTBEAT_MS = WATCHDOG_TIMEOUT_SEC * 1000.0 / 4.0
"""心跳周期：400ms 看门狗的四分之一，容忍连丢 3 次心跳。"""

DEFAULT_WATCHDOG_MS = WATCHDOG_TIMEOUT_SEC * 1000.0
"""固件主机静默看门狗（不可放宽）。"""

DEFAULT_MIN_CMD_GAP_MS = 15.0
"""任意两条下行指令的最小间隔（串口与固件解析都需要喘息）。"""

DEFAULT_DIAG_POLL_MS = 1000.0
"""`DIAG?` 轮询周期（1Hz，异步）。"""

DEFAULT_TICK_MS = 5.0
"""写线程的调度粒度；只影响心跳/到期的抖动，不影响指令语义。"""

DEFAULT_QUEUE_CAPACITY = 32
"""待发队列容量；满则丢最旧普通指令，全松指令永远保留。"""

DEFAULT_RELEASE_REPEAT = 3
"""全松连发次数（串口丢字节容错）。"""

DEFAULT_RELEASE_GAP_MS = 20.0
"""全松连发间隔。"""

DEFAULT_RELEASE_DEDUP_MS = 500.0
"""同一时间段内重复请求全松的去重窗口。"""


@dataclass(frozen=True, slots=True)
class ShellConfig:
    """安全壳参数。默认值偏保守，改动前请先读文档 §3.5。"""

    heartbeat_ms: float = DEFAULT_HEARTBEAT_MS
    watchdog_ms: float = DEFAULT_WATCHDOG_MS
    min_cmd_gap_ms: float = DEFAULT_MIN_CMD_GAP_MS
    key_hold_max_ms: float = float(DEFAULT_MAX_HOLD_GUARD_MS)
    diag_poll_ms: float = DEFAULT_DIAG_POLL_MS
    tick_ms: float = DEFAULT_TICK_MS
    queue_capacity: int = DEFAULT_QUEUE_CAPACITY
    release_repeat: int = DEFAULT_RELEASE_REPEAT
    release_gap_ms: float = DEFAULT_RELEASE_GAP_MS
    release_dedup_ms: float = DEFAULT_RELEASE_DEDUP_MS
    expected_fw_version: str = FW_VERSION

    def __post_init__(self) -> None:
        if self.heartbeat_ms <= 0:
            raise ValueError("heartbeat_ms 必须为正")
        if self.watchdog_ms <= 0:
            raise ValueError("watchdog_ms 必须为正")
        # 心跳必须比看门狗小得多：小于一半才允许（留一次丢包余量），4 倍余量是默认值。
        if self.heartbeat_ms * 2 > self.watchdog_ms:
            raise ValueError(
                f"heartbeat_ms({self.heartbeat_ms}) 必须 <= watchdog_ms({self.watchdog_ms})/2，"
                "否则一次丢包就会让固件误判主机死亡并全松键"
            )
        if self.min_cmd_gap_ms < 0:
            raise ValueError("min_cmd_gap_ms 不允许负数")
        if self.key_hold_max_ms <= 0:
            raise ValueError("key_hold_max_ms 必须为正（固件无单键上限，本层不可关闭）")
        if self.diag_poll_ms <= 0:
            raise ValueError("diag_poll_ms 必须为正")
        if self.tick_ms <= 0:
            raise ValueError("tick_ms 必须为正")
        if self.queue_capacity < 1:
            raise ValueError("queue_capacity 至少为 1")
        if self.release_repeat < 1:
            raise ValueError("release_repeat 至少为 1（退出必须至少发一次 R）")
        if self.release_gap_ms < 0:
            raise ValueError("release_gap_ms 不允许负数")


@dataclass(frozen=True, slots=True)
class ShellHealth:
    """安全壳健康快照（只读；UI 面板与日志共用）。

    `fw_watchdog_latched` 来自 `DIAG?` 的 **锁存位**，不是触发次数——触发次数
    由 host 侧 `heartbeat_gap_trips` 自算（固件没有计数器，见文档 §11.4）。
    """

    fw_version: str
    fw_expected: str
    fw_mismatch: bool
    uptime_ms: int
    fw_watchdog_latched: bool
    link_down: bool
    heartbeat_count: int
    heartbeat_gap_trips: int
    host_guard_trips: int
    pulse_full_count: int
    pulse_clamped_count: int
    protocol_error_count: int
    rejected_command_count: int
    dropped_command_count: int
    write_count: int
    queue_depth: int
    last_cmd_id: int
    last_write_at: float
    last_diag_at: float | None
    alerts: tuple[str, ...]


@dataclass(slots=True)
class _Counters:
    """内部可变的计数容器（不对外暴露，避免调用方误改）。"""

    fw_version: str = ""
    uptime_ms: int = 0
    fw_watchdog_latched: bool = False
    link_down: bool = False
    heartbeat_count: int = 0
    heartbeat_gap_trips: int = 0
    host_guard_trips: int = 0
    pulse_full_count: int = 0
    pulse_clamped_count: int = 0
    protocol_error_count: int = 0
    rejected_command_count: int = 0
    dropped_command_count: int = 0
    write_count: int = 0
    last_cmd_id: int = -1
    last_write_at: float = 0.0
    last_diag_at: float | None = None
    alerts: deque[str] = field(default_factory=lambda: deque(maxlen=16))


@dataclass(slots=True)
class _Hold:
    """影子态：一个"host 认为正按着"的键。"""

    guard_deadline_at: float
    cmd_id: int


@dataclass(frozen=True, slots=True)
class _PlannedPulse:
    """排队中的延时脉冲（固件 `P:` 没有 delay 字段，只能 host 侧等待）。"""

    key: str
    duration_ms: int
    due_at: float
    cmd_id: int


class AsciiShell:
    """`CommandSender` 的 ASCII 实现（固件 1.3.1）。"""

    def __init__(
        self,
        transport: SerialTransport,
        cfg: ShellConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        autostart: bool = True,
    ) -> None:
        self._transport = transport
        self._cfg = cfg or ShellConfig()
        self._clock = clock
        self._sleep = sleep
        self._counters = _Counters(last_write_at=clock())
        self._queue: deque[ShellCommand] = deque()
        self._hold_shadow: dict[str, _Hold] = {}
        self._pending_pulses: list[_PlannedPulse] = []
        self._feedbacks: deque[ShellFeedback] = deque(maxlen=64)
        self._lock = threading.Lock()
        self._next_write_at = 0.0
        self._next_heartbeat_at = clock() + self._cfg.heartbeat_ms / 1000.0
        self._next_diag_at = clock() + self._cfg.diag_poll_ms / 1000.0
        self._last_release_at: float | None = None
        self._last_release_keys: tuple[str, ...] = ()
        self._last_release_cmd_id: int = -1
        self._released_once = False
        self._closed = False
        self._atexit_installed = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if autostart:
            self.start()
            # 自动启动的实例同时自动兜底退出：进程正常退出时也一定会先发 `R`。
            # 单测用 `autostart=False`，避免 atexit 钩子互相污染。
            self.install_atexit()

    # ------------------------------------------------------------------ 生命周期

    def start(self) -> None:
        """启动单写线程（幂等）。"""
        if self._closed or self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="hw-shell", daemon=True)
        self._thread.start()

    @property
    def running(self) -> bool:
        """写线程是否在跑。"""
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        """停止并关闭（等价 `close()`）。"""
        self.close()

    def close(self, reason: str = "close") -> None:
        """关闭：**先连发 `R`，再关端口**，幂等。

        退出路径必须走这里（`atexit` / `__exit__` / 上层收口），绝不能只 set 一个 Event
        就撒手——否则人一关窗口，游戏里那个键就一直按着。
        """
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(self._cfg.tick_ms / 1000.0 * 20)
        self._thread = None
        self.release_all(reason, force=True)
        self._read_replies()
        self._transport.close()

    def install_atexit(self) -> None:
        """注册退出钩子（幂等）；`close()` 自身也幂等，因此重复注册无副作用。"""
        if self._atexit_installed:
            return
        import atexit

        self._atexit_installed = True
        atexit.register(self.close, "atexit")

    def __enter__(self) -> "AsciiShell":
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close("context_exit")

    # ------------------------------------------------------------------ 端口：发送

    def send(self, command: ShellCommand) -> None:
        """`CommandSender` 端口：只入队，永不阻塞、永不抛异常。

        串口异常一律在写线程内消化（记 `link_down` 与告警），因为安全路径不能因为
        "串口此刻抖了一下"就崩掉 60Hz 闭环——真正该做的是让上层看到健康度并降级。
        """
        if self._closed:
            return
        with self._lock:
            if len(self._queue) >= self._cfg.queue_capacity:
                self._evict_for(command)
            self._queue.append(command)

    def _evict_for(self, incoming: ShellCommand) -> None:
        """队列满时的取舍：全松永远保留，其次丢最旧的普通指令。"""
        if incoming.release_all:
            for index, queued in enumerate(self._queue):
                if not queued.release_all:
                    del self._queue[index]
                    self._counters.dropped_command_count += 1
                    return
            self._queue.popleft()  # 全是全松：丢最旧的那条（仍有后续重发兜底）
            self._counters.dropped_command_count += 1
            return
        for index, queued in enumerate(self._queue):
            if not queued.release_all:
                del self._queue[index]
                self._counters.dropped_command_count += 1
                return
        # 清一色全松：宁可丢这条普通指令，也不能挤掉全松
        self._counters.dropped_command_count += 1

    # ------------------------------------------------------------------ 主循环

    def pump(self, now: float | None = None) -> None:
        """推进一次：读回包 → 空窗自愈 → 到期脉冲 → 发队列 → 守卫 → 心跳 → 诊断。

        线程里按 `tick_ms` 反复调用；单测可直接用假时钟逐步推进，不需要 sleep。
        顺序刻意如此：**先读回包**（尽快发现 `E:*` 与看门狗锁存），**再发指令**
        （保证本轮写出的指令不会被上一轮的错误状态误判）。
        """
        at = self._clock() if now is None else now
        self._read_replies()
        self._check_heartbeat_gap(at)
        self._service_pulses(at)
        self._service_queue(at)
        self._service_hold_guard(at)
        self._service_heartbeat(at)
        self._service_diag(at)

    def _loop(self) -> None:
        tick_s = self._cfg.tick_ms / 1000.0
        while not self._stop.is_set():
            try:
                self.pump()
            except Exception as exc:  # noqa: BLE001 - 写线程绝不允许因单次异常退出
                self._alert(f"pump_failed:{type(exc).__name__}:{exc}")
            self._stop.wait(tick_s)

    # ------------------------------------------------------------------ 指令下发

    def _service_queue(self, now: float) -> None:
        if now < self._next_write_at:
            return
        with self._lock:
            if not self._queue:
                return
            command = self._queue.popleft()
        plan = self._plan(command, now)
        if plan is None:
            self._next_write_at = now + self._cfg.min_cmd_gap_ms / 1000.0
            return
        for line in plan:
            if not self._write(line):
                # 写到一半失败：host 无法知道固件收了几行 → 影子态一律作废并按"全松"收敛，
                # 宁可下一轮重发 D:，也不能留下"以为还按着"的幽灵键。
                self._hold_shadow.clear()
                self._pending_pulses.clear()
                self._alert(f"desync_after_write_fail:cmd={command.cmd_id}")
                return
        self._counters.last_cmd_id = int(command.cmd_id)
        self._next_write_at = now + self._cfg.min_cmd_gap_ms / 1000.0

    def _plan(self, command: ShellCommand, now: float) -> tuple[str, ...] | None:
        """把一条指令翻译成若干行；**先整体校验再写**，绝不发出半条指令。

        返回 None 表示整条被拒（键名非法等），调用方据此保持影子态不变——
        这是"宁可不动，也不能 host 与固件对不上"的具体实现。
        """
        if command.release_all:
            self._remember_release(command, now)
            return (LINE_RELEASE_ALL,)
        holds: list[str] = []
        try:
            holds = [canonical_key(key) for key in command.desired_holds]
            releases = [key for key in self._hold_shadow if key not in holds]
            presses = [key for key in holds if key not in self._hold_shadow]
            # 先松后按：换向（左→右）时绝不允许两个相反方向键同时按着。
            lines = [line_up(key) for key in releases]
            lines.extend(line_down(key) for key in presses)
            pulse_lines = [line_pulse(p.key, p.hold_ms) for p in command.pulses if p.delay_ms <= 0]
        except AsciiProtoError as exc:
            self._counters.rejected_command_count += 1
            self._alert(f"reject:{command.cmd_id}:{exc}")
            return None

        lines.extend(pulse_lines)
        # 提交影子态：只有确定要写的行才改动影子态。
        for key in releases:
            self._hold_shadow.pop(key, None)
        guard_ms = self._effective_guard_ms(command)
        # **重申即续命**：上层每帧重申同一 hold 说明它还在要这个键，把 host 侧上限往后推；
        # 只有"没人再重申"的孤儿 hold 才会到期强松。1.3.1 没有 `renew_hold`，这是它的等价物
        # （否则持续移动会在 1.2s 处被周期性打断，表现为角色一顿一顿地走）。
        for key in holds:
            self._hold_shadow[key] = _Hold(
                guard_deadline_at=now + guard_ms / 1000.0, cmd_id=int(command.cmd_id)
            )
        for pulse in command.pulses:
            clamped, changed = clamp_pulse_ms(pulse.hold_ms)
            if changed:
                self._counters.pulse_clamped_count += 1
                self._alert(f"pulse_clamped:{pulse.key}:{pulse.hold_ms}->{clamped}")
            if pulse.delay_ms > 0:
                self._pending_pulses.append(
                    _PlannedPulse(
                        key=canonical_key(pulse.key),
                        duration_ms=clamped,
                        due_at=now + pulse.delay_ms / 1000.0,
                        cmd_id=int(command.cmd_id),
                    )
                )
        if not lines:
            # 指令与影子态一致（重复下发同一条 hold）：不发任何行，但 cmd_id 仍要记住，
            # 否则上层会误以为指令丢了。
            self._counters.last_cmd_id = int(command.cmd_id)
        return tuple(lines)

    def _effective_guard_ms(self, command: ShellCommand) -> float:
        """本指令的按住上限：显式 guard 优先，否则用默认上限。

        注意这里**不做**"豁免就免上限"的处理：固件没有单键计时，host 侧上限是唯一兜底
        （文档 §11.5 风险 1），一旦按豁免放行就等于把"卡键无上限"重新装回来。
        """
        guard = int(command.max_hold_guard_ms)
        if guard > 0:
            return float(guard)
        return float(self._cfg.key_hold_max_ms)

    def _service_hold_guard(self, now: float) -> None:
        """host 侧 Longest-Hold：到期即 `U:`，并记一次 `host_guard_trips`。"""
        expired = [key for key, hold in self._hold_shadow.items() if now >= hold.guard_deadline_at]
        for key in expired:
            del self._hold_shadow[key]
            try:
                line = line_up(key)
            except AsciiProtoError:  # 理论上不可能（键名已规范化过）
                continue
            if self._write(line):
                self._counters.host_guard_trips += 1
                self._alert(f"host_guard_trip:{key}")

    def _service_pulses(self, now: float) -> None:
        """到期的延时脉冲（`delay_ms > 0`）此时才发 `P:`。"""
        due = [p for p in self._pending_pulses if p.due_at <= now]
        if not due:
            return
        self._pending_pulses = [p for p in self._pending_pulses if p.due_at > now]
        for pulse in due:
            try:
                line = line_pulse(pulse.key, pulse.duration_ms)
            except AsciiProtoError as exc:
                self._alert(f"pulse_reject:{pulse.key}:{exc}")
                continue
            if self._write(line):
                self._counters.last_cmd_id = pulse.cmd_id

    # ------------------------------------------------------------------ 心跳 / 诊断

    def _service_heartbeat(self, now: float) -> None:
        if now < self._next_heartbeat_at:
            return
        # 心跳不发就全松：因此这条写入失败必须让下一次立刻重试，而不是等一个周期。
        if self._write(LINE_HEARTBEAT):
            self._counters.heartbeat_count += 1
            self._next_heartbeat_at = now + self._cfg.heartbeat_ms / 1000.0
        else:
            self._next_heartbeat_at = now

    def _check_heartbeat_gap(self, now: float) -> None:
        """心跳空窗 → 固件必然已全松 → 影子态作废并补发 `R`。

        固件看门狗**不主动上报**（源码如此），host 只能靠自己的时间线推断。
        这里不推断就会出人命级的失步：host 以为键还按着，于是不再发 `D:`，
        而游戏里角色其实已经停了。
        """
        gap_ms = (now - self._counters.last_write_at) * 1000.0
        if gap_ms <= self._cfg.watchdog_ms:
            return
        if self._hold_shadow:
            self._alert(f"watchdog_gap:{gap_ms:.0f}ms:assume_released")
        self._counters.heartbeat_gap_trips += 1
        self._hold_shadow.clear()
        self._pending_pulses.clear()
        self._write(LINE_RELEASE_ALL)

    def _service_diag(self, now: float) -> None:
        if now < self._next_diag_at:
            return
        if self._write(LINE_DIAG):
            self._next_diag_at = now + self._cfg.diag_poll_ms / 1000.0

    def query_version(self) -> None:
        """请求一次 `V`（版本协商）；回包异步进 `health()`。"""
        self._write(LINE_VERSION)

    def feed_reply_line(self, line: str) -> None:
        """直接投喂一行回包（离线回放 / 诊断面板 / 单测用）。

        语义与从串口读到完全相同：走同一个 `parse_reply` 与同一套计数，
        因此"手工灌一行 `DIAG ...`"不会绕过任何校验。
        """
        self._handle_reply(parse_reply(line))

    # ------------------------------------------------------------------ 全松收口

    def release_all(self, reason: str = "manual", *, force: bool = False) -> ShellFeedback | None:
        """统一全松：连发 `release_repeat` 次 `R`，**不看 ACK 直写**。

        - 幂等：`release_dedup_ms` 内重复请求直接返回（除非 `force=True`，如退出路径）；
        - 影子态立刻清空：宁可多发一次 `R`，也不能留下"以为还按着"的残留。
        """
        now = self._clock()
        if (
            not force
            and self._last_release_at is not None
            and (now - self._last_release_at) * 1000.0 < self._cfg.release_dedup_ms
        ):
            return None
        self._last_release_at = now
        self._last_release_keys = tuple(sorted(self._hold_shadow))
        self._last_release_cmd_id = int(self._counters.last_cmd_id)
        self._released_once = True
        self._hold_shadow.clear()
        self._pending_pulses.clear()
        for index in range(self._cfg.release_repeat):
            if not self._write(LINE_RELEASE_ALL):
                break
            if index + 1 < self._cfg.release_repeat:
                self._sleep(self._cfg.release_gap_ms / 1000.0)
        self._alert(f"release_all:{reason}")
        self._read_replies()
        # 只有真的读到 `OK:R` 才算 acked；固件对其它命令不回包，不能凭空造 ACK。
        for feedback in reversed(self._feedbacks):
            if feedback.acked:
                return feedback
        return None

    def _remember_release(self, command: ShellCommand, now: float) -> None:
        """记录一条由上层发来的 `release_all`（用于把 `OK:R` 归因回它的 `cmd_id`）。"""
        self._last_release_keys = tuple(sorted(self._hold_shadow))
        self._last_release_cmd_id = int(command.cmd_id)
        self._last_release_at = now
        self._released_once = True
        self._hold_shadow.clear()
        self._pending_pulses.clear()

    # ------------------------------------------------------------------ 回包

    def _read_replies(self, limit: int = 32) -> None:
        for _ in range(limit):
            try:
                line = self._transport.read_line(0)
            except Exception as exc:  # noqa: BLE001 - 串口读异常按链路断开处理
                self._mark_link_down(f"read:{type(exc).__name__}:{exc}")
                return
            if line is None:
                return
            self._handle_reply(parse_reply(line))

    def _handle_reply(self, reply: Reply) -> None:
        if reply.kind is ReplyKind.OK_RELEASE:
            self._feedbacks.append(
                ShellFeedback(
                    cmd_id=self._last_release_cmd_id,
                    received_at=self._clock(),
                    acked=True,
                    applied_holds=(),
                    released_keys=self._last_release_keys,
                    trigger_source=TriggerSource.SW_CMD,
                )
            )
            return
        if reply.kind is ReplyKind.VERSION:
            self._counters.fw_version = reply.version
            if reply.version != self._cfg.expected_fw_version:
                self._alert(f"fw_version:{reply.version}!=expected:{self._cfg.expected_fw_version}")
            return
        if reply.kind is ReplyKind.DIAG and reply.diag is not None:
            self._apply_diag(reply.diag)
            return
        if reply.kind is ReplyKind.ERROR:
            self._counters.protocol_error_count += 1
            if reply.error == "pulse_full":
                self._counters.pulse_full_count += 1
            self._alert(f"fw_error:{reply.error}")
            self._feedbacks.append(
                ShellFeedback(
                    cmd_id=self._counters.last_cmd_id,
                    received_at=self._clock(),
                    acked=False,
                    trigger_source=TriggerSource.SW_CMD,
                )
            )
            return
        self._counters.protocol_error_count += 1
        self._alert(f"unknown_reply:{reply.raw[:24]}")

    def _apply_diag(self, diag: DiagFlag) -> None:
        """`DIAG` 只读镜像：**绝不**把 `fw_wd` 当成触发次数（固件没有计数器）。"""
        self._counters.fw_version = diag.fw_version
        self._counters.uptime_ms = diag.uptime_ms
        self._counters.fw_watchdog_latched = diag.fw_watchdog_latched
        self._counters.last_diag_at = self._clock()
        if diag.fw_version != self._cfg.expected_fw_version:
            self._alert(f"fw_version:{diag.fw_version}!=expected:{self._cfg.expected_fw_version}")

    # ------------------------------------------------------------------ 写入

    def _write(self, line: str) -> bool:
        # 刻意**不**在 `_closed` 时拒写：`close()` 本身就要在收尾阶段发 `R`，
        # 把关闭闸门放在这里会让"退出必发 R"变成一句空话。
        try:
            self._transport.write_line(line)
        except Exception as exc:  # noqa: BLE001 - 串口异常一律转成健康度
            self._mark_link_down(f"write:{type(exc).__name__}:{exc}")
            return False
        self._counters.write_count += 1
        self._counters.last_write_at = self._clock()
        if self._counters.link_down:
            self._mark_link_up()
        return True

    def _mark_link_down(self, detail: str) -> None:
        if not self._counters.link_down:
            self._alert(f"link_down:{detail}")
        self._counters.link_down = True

    def _mark_link_up(self) -> None:
        self._counters.link_down = False
        self._alert("link_up")

    # ------------------------------------------------------------------ 读取

    def drain_feedback(self) -> tuple[ShellFeedback, ...]:
        """取走待处理回执（上层用它回填预测）。"""
        items = tuple(self._feedbacks)
        self._feedbacks.clear()
        return items

    def health(self) -> ShellHealth:
        """健康快照。"""
        counters = self._counters
        with self._lock:
            depth = len(self._queue)
        return ShellHealth(
            fw_version=counters.fw_version,
            fw_expected=self._cfg.expected_fw_version,
            fw_mismatch=bool(
                counters.fw_version and counters.fw_version != self._cfg.expected_fw_version
            ),
            uptime_ms=counters.uptime_ms,
            fw_watchdog_latched=counters.fw_watchdog_latched,
            link_down=counters.link_down,
            heartbeat_count=counters.heartbeat_count,
            heartbeat_gap_trips=counters.heartbeat_gap_trips,
            host_guard_trips=counters.host_guard_trips,
            pulse_full_count=counters.pulse_full_count,
            pulse_clamped_count=counters.pulse_clamped_count,
            protocol_error_count=counters.protocol_error_count,
            rejected_command_count=counters.rejected_command_count,
            dropped_command_count=counters.dropped_command_count,
            write_count=counters.write_count,
            queue_depth=depth,
            last_cmd_id=counters.last_cmd_id,
            last_write_at=counters.last_write_at,
            last_diag_at=counters.last_diag_at,
            alerts=tuple(counters.alerts),
        )

    @property
    def held_keys(self) -> tuple[str, ...]:
        """host 认为正在按住的键（影子态；用于上层对账与日志）。"""
        return tuple(sorted(self._hold_shadow))

    def _alert(self, message: str) -> None:
        alerts = self._counters.alerts
        if not alerts or alerts[-1] != message:
            alerts.append(message)


__all__ = [
    "DEFAULT_HEARTBEAT_MS",
    "DEFAULT_WATCHDOG_MS",
    "DEFAULT_MIN_CMD_GAP_MS",
    "DEFAULT_DIAG_POLL_MS",
    "DEFAULT_QUEUE_CAPACITY",
    "ShellConfig",
    "ShellHealth",
    "AsciiShell",
]
