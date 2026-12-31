"""串口传输抽象 + 固件 1.3.1 的**离线仿真**（Mock）。

分三部分：

1. ``SerialTransport``：最小端口协议（写一行、非阻塞读一行、关端口）。刻意只有三个方法，
   这样"真实 pyserial"、"Mock 固件"、"TCP 桥"都能注入，且 `AsciiShell` 不依赖任何具体实现。
2. ``MockFirmwareTransport``：**按固件源码逐条对齐**的行为仿真（不是"随便回点东西"），
   用于无硬件的闭环回归：键名解析、脉冲槽满即释放、400ms 主机静默看门狗全释放、
   `OK:R`/`V:`/`DIAG`/`E:*` 回包。仿真与真机的差异属"未验证项"，见文档 §12。
3. ``StreamSerialTransport``：真实 pyserial 的**鸭子类型**包装（只要求对象有
   ``write``/``read``/``in_waiting``/``close``），因此不必把 pyserial 变成硬依赖。

安全语义提醒（Mock 也必须遵守，否则测试会给假信心）：
- 看门狗触发时**不主动上报**（固件源码如此：主机疑似已死时写串口可能阻塞）；
  host 只能在下一轮 `DIAG?` 的 `fw_wd` 里看到锁存位，或靠自己的心跳空窗自算。
- `P:` 槽满时该键**立即释放**并回 `E:pulse_full`——绝不排队、不允许卡键。
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from hardware_shell.ascii_protocol import (
    FW_VERSION,
    LINE_PAYLOAD_MAX,
    MAX_PULSES,
    AsciiProtoError,
    canonical_key,
    clamp_pulse_ms,
)


@runtime_checkable
class SerialTransport(Protocol):
    """串口端口协议：只做字节搬运，不含任何指令语义。"""

    @property
    def is_open(self) -> bool:
        """端口是否仍可写。"""
        ...

    def write_line(self, line: str) -> None:
        """写一行（实现负责补行尾），失败抛 ``OSError``。"""
        ...

    def read_line(self, timeout_ms: int = 0) -> str | None:
        """读一行；无数据返回 ``None``（**不允许阻塞等待**，否则卡住心跳线程）。"""
        ...

    def close(self) -> None:
        """关闭端口；幂等。"""
        ...


# --------------------------------------------------------------------------------------
# Mock 固件
# --------------------------------------------------------------------------------------


class MockFirmwareTransport:
    """固件 1.3.1 的行为仿真（内存态，无线程，时钟可注入）。

    与 `docs/reference/firmware/leonardo_hid.ino` 的对应关系：
    ``handleLine`` → `_handle_line`；``servicePulses`` → `_service_pulses`；
    ``loop`` 里的 400ms 看门狗 → `_service_watchdog`；``reportDiag`` → `_diag_line`。
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *,
        fw_version: str = FW_VERSION,
        watchdog_ms: float = 400.0,
        max_pulses: int = MAX_PULSES,
        enable_hw_estop: bool = False,
    ) -> None:
        self._clock = clock
        self._fw_version = fw_version
        self._watchdog_ms = float(watchdog_ms)
        self._max_pulses = int(max_pulses)
        self._enable_hw_estop = bool(enable_hw_estop)

        self._open = True
        self._outbox: deque[str] = deque()
        self._holds: list[str] = []
        self._pulses: dict[str, float] = {}
        self._last_host_msg_at = clock()
        self._boot_at = clock()
        self._wd_latched = False

        # ---- 观测面（测试与排障用，只增不改语义）----
        self.received: list[str] = []
        """固件收到的全部合法行（不含被丢弃的超长行）。"""

        self.watchdog_trips = 0
        """看门狗**触发次数**（固件本身没有这个计数，这里是仿真侧统计）。"""

        self.rejected: list[str] = []
        """被固件拒绝的行（`E:*` 对应的原始行），用于断言"host 是否发了脏行"。"""

        # ---- 故障注入 ----
        self.fail_write = False
        """为 True 时 `write_line` 抛 `OSError`，模拟 USB 掉线/串口被独占。"""

        self.mute = False
        """为 True 时不产生任何回包（模拟串口丢字节、或固件卡在别处）。"""

    # ------------------------------------------------------------------ 端口协议

    @property
    def is_open(self) -> bool:
        return self._open

    def write_line(self, line: str) -> None:
        if not self._open:
            raise OSError("mock: 端口已关闭")
        if self.fail_write:
            raise OSError("mock: 注入写入失败（模拟 USB 掉线）")
        self._tick()
        text = line.strip()
        if not text:
            return  # 固件对空行不刷新看门狗、也不回包
        if len(text) > LINE_PAYLOAD_MAX:
            # 固件：超长整行丢弃 + E:overflow，且**不**刷新主机存活时间
            self.rejected.append(text)
            self._emit("E:overflow")
            return
        self.received.append(text)
        self._last_host_msg_at = self._clock()
        self._handle_line(text)

    def read_line(self, timeout_ms: int = 0) -> str | None:
        del timeout_ms  # 仿真永不阻塞；真实端口由 StreamSerialTransport 自己处理
        self._tick()
        if self.mute or not self._outbox:
            return None
        return self._outbox.popleft()

    def close(self) -> None:
        self._open = False

    # ------------------------------------------------------------------ 观测面

    @property
    def held(self) -> frozenset[str]:
        """固件当前真正按着的键（持续按住 ∪ 未到期脉冲）。"""
        return frozenset(self._holds) | frozenset(self._pulses)

    @property
    def pulses(self) -> dict[str, float]:
        """当前活跃脉冲：键 → 到期时刻（秒）。"""
        return dict(self._pulses)

    @property
    def last_host_msg_at(self) -> float:
        """最近一次收到合法行的时刻（看门狗计时起点）。"""
        return self._last_host_msg_at

    @property
    def watchdog_latched(self) -> bool:
        """固件看门狗当前是否处于"全释放锁存"状态。"""
        self._tick()
        return self._wd_latched

    def pending_replies(self) -> int:
        """尚未被 host 读走的回包条数。"""
        return len(self._outbox)

    # ------------------------------------------------------------------ 内部：固件行为

    def _tick(self) -> None:
        self._service_pulses()
        self._service_watchdog()

    def _service_pulses(self) -> None:
        now = self._clock()
        # 到期只清脉冲槽；若该键同时被 `D:` 按住，持续按住不受影响（固件同样只 release 脉冲槽）
        for key in [key for key, at in self._pulses.items() if now >= at]:
            del self._pulses[key]

    def _service_watchdog(self) -> None:
        now = self._clock()
        if (now - self._last_host_msg_at) * 1000.0 > self._watchdog_ms:
            if not self._wd_latched:
                self._release_everything()
                self._wd_latched = True
                self.watchdog_trips += 1
                # 刻意不回任何包：固件源码注释"此处不打印调试信息"
        else:
            self._wd_latched = False

    def _release_everything(self) -> None:
        self._holds.clear()
        self._pulses.clear()

    def _handle_line(self, line: str) -> None:
        if line == "R":
            self._release_everything()
            self._emit("OK:R")
            return
        if line == "H":
            return  # 心跳只刷新 lastHostMsgMs（已在上层完成）
        if line == "V":
            self._emit(f"V:{self._fw_version}")
            return
        if line == "DIAG?":
            self._emit(self._diag_line())
            return
        if line.startswith("D:"):
            self._key_down(line[2:])
            return
        if line.startswith("U:"):
            self._key_up(line[2:])
            return
        if line.startswith("P:"):
            self._pulse(line[2:])
            return
        self.rejected.append(line)
        self._emit("E:unknown")

    def _key_down(self, name: str) -> None:
        key = self._resolve(name)
        if key is None:
            return
        if key not in self._holds:
            self._holds.append(key)

    def _key_up(self, name: str) -> None:
        key = self._resolve(name)
        if key is None:
            return
        if key in self._holds:
            self._holds.remove(key)

    def _pulse(self, payload: str) -> None:
        name, sep, duration = payload.partition(":")
        if not sep:
            self.rejected.append(f"P:{payload}")
            self._emit("E:proto")
            return
        key = self._resolve(name)
        if key is None:
            return
        try:
            ms = int(duration)
        except ValueError:
            self.rejected.append(f"P:{payload}")
            self._emit("E:proto")
            return
        ms, _ = clamp_pulse_ms(ms)
        release_at = self._clock() + ms / 1000.0
        if key in self._pulses:
            # 同键脉冲续期，不重复占槽（固件行为）
            self._pulses[key] = release_at
            return
        if len(self._pulses) >= self._max_pulses:
            # 槽满：立即释放该键并报告，绝不排队卡键
            if key in self._holds:
                self._holds.remove(key)
            self.rejected.append(f"P:{payload}")
            self._emit("E:pulse_full")
            return
        self._pulses[key] = release_at

    def _resolve(self, name: str) -> str | None:
        """键名解析；非法即回 `E:key` 并返回 None（固件行为）。"""
        try:
            return canonical_key(name)
        except AsciiProtoError:
            self.rejected.append(name)
            self._emit("E:key")
            return None

    def _diag_line(self) -> str:
        d2_raw = 1 if self._enable_hw_estop else -1
        return (
            f"DIAG fw={self._fw_version} hw_estop={1 if self._enable_hw_estop else 0}"
            f" d2_raw={d2_raw} fw_wd={1 if self._wd_latched else 0}"
            f" up_ms={int((self._clock() - self._boot_at) * 1000.0)} pulses={len(self._pulses)}"
        )

    def _emit(self, line: str) -> None:
        if self.mute:
            return
        self._outbox.append(line)


# --------------------------------------------------------------------------------------
# 真实串口（鸭子类型包装）
# --------------------------------------------------------------------------------------


class StreamSerialTransport:
    """把任意"类文件"串口对象包成 `SerialTransport`。

    只要求目标对象具备 ``write(bytes)``、``read(n) -> bytes``、``in_waiting``、``close()``；
    pyserial 的 `Serial` 正好满足，因此**不必把它变成硬依赖**（绿色版打包时再装）。

    已知限制（属未验证项）：真机 COM 口在打开瞬间可能因 DTR 复位重枚举，本包装不做重连；
    重连策略必须由上层（运维壳/启动器）实现，且重连期间必须保持 `L1`。
    """

    def __init__(
        self,
        port: object,
        *,
        encoding: str = "ascii",
        terminator: str = "\n",
    ) -> None:
        self._port = port
        self._encoding = encoding
        self._terminator = terminator
        self._buffer = ""
        self._open = True

    @property
    def is_open(self) -> bool:
        return self._open

    def write_line(self, line: str) -> None:
        if not self._open:
            raise OSError("串口已关闭")
        payload = (line + self._terminator).encode(self._encoding)
        self._port.write(payload)  # type: ignore[attr-defined]
        flush = getattr(self._port, "flush", None)
        if callable(flush):
            flush()

    def read_line(self, timeout_ms: int = 0) -> str | None:
        del timeout_ms  # 非阻塞：有无数据由 in_waiting 决定，读不到就返回 None
        if not self._open:
            return None
        if self._terminator in self._buffer:
            line, _, rest = self._buffer.partition(self._terminator)
            self._buffer = rest
            return line.strip()
        waiting = int(getattr(self._port, "in_waiting", 0) or 0)
        if waiting <= 0:
            return None
        chunk = self._port.read(waiting)  # type: ignore[attr-defined]
        self._buffer += bytes(chunk).decode(self._encoding, errors="replace")
        if self._terminator in self._buffer:
            line, _, rest = self._buffer.partition(self._terminator)
            self._buffer = rest
            return line.strip()
        return None

    def close(self) -> None:
        if not self._open:
            return
        self._open = False
        try:
            self._port.close()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - 关端口失败不应影响退出流程
            pass


__all__ = ["SerialTransport", "MockFirmwareTransport", "StreamSerialTransport"]
